import { computed, inject, onBeforeUnmount, ref, watch, type Ref } from 'vue'
import { PluginStreamClient, type PluginStreamClientStatus, type StreamTicket } from '@tenon/plugin-sdk'
import { trainingApiErrorStatus, unwrapTrainingApiPayload, useTrainingApi, type TrainingHttpClient } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { hasUnsafeUrlCharacters } from './urlCharacters.ts'

/**
 * wheelhouse 构建日志：历史快照 + 实时 SSE 增量 + 终态通知。
 *
 * 数据来源分两段：
 * 1. 先 GET 历史快照（构建结束后仍可回看，刷新页面也不丢）；
 * 2. 若构建尚未结束，再订阅 `plugin/training-core/wheelhouse/<build_id>`，
 *    接收 `training.wheelhouse.log` 增量与 `training.wheelhouse.status` 终态。
 *
 * 终态到达后主动断开，避免流关闭后反复重连。
 */

const LOG_EVENT = 'training.wheelhouse.log'
const STATUS_EVENT = 'training.wheelhouse.status'
const TERMINAL_STATUSES = new Set(['ready', 'failed'])
const MAX_RENDER_CHARS = 512 * 1024

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

interface LogSnapshot {
  buildId: string
  status: string
  totalSequences: number
  truncated: boolean
  text: string
  errorMessage: string
}

export interface WheelhouseTerminalState {
  status: string
  errorMessage: string
}

export function useWheelhouseBuildLog(options: {
  buildId: Readonly<Ref<string>>
  /** 订阅开关；关闭时只保留已有快照，不再发起请求。 */
  enabled: Readonly<Ref<boolean>>
  /** 是否读取历史快照（纯终态监听的场景传 false）。 */
  loadSnapshot?: boolean
  ticketPath: () => { presetId: string; versionId: string }
  onFinished?: (status: string) => void
}) {
  const http = inject<TrainingHttpClient | null>('httpClient', null)
  const sdk = inject<{ pluginId?: string | null } | null>('pluginSDK', null)
  const { hasPermission } = useTrainingApi()
  const allowed = computed(() => hasPermission('plugin.training-core.env.read'))

  const text = ref('')
  const truncated = ref(false)
  const loading = ref(false)
  const historyFailed = ref(false)
  const accessError = ref<'denied' | 'missing' | null>(null)
  const status = ref<PluginStreamClientStatus>('idle')
  const snapshotStatus = ref('')
  const terminal = ref<WheelhouseTerminalState | null>(null)

  let generation = 0
  let controller: AbortController | null = null
  let client: PluginStreamClient | null = null
  // 已渲染到的最后一个事件序号：快照与 SSE 增量按 seq 去重/补齐缺口。
  let renderedSeq = 0
  // 补读快照的互斥标记：SSE 重连可能并发触发 catchUp。
  let catchingUp = false

  const finished = computed(() => terminal.value !== null || TERMINAL_STATUSES.has(snapshotStatus.value))

  function resetState(): void {
    text.value = ''
    truncated.value = false
    historyFailed.value = false
    accessError.value = null
    terminal.value = null
    snapshotStatus.value = ''
    status.value = 'idle'
    renderedSeq = 0
    catchingUp = false
  }

  function rejectAccess(error: unknown): boolean {
    const code = trainingApiErrorStatus(error)
    if (code !== 401 && code !== 403 && code !== 404) return false
    accessError.value = code === 404 ? 'missing' : 'denied'
    text.value = ''
    client?.close()
    return true
  }

  /**
   * 合并一段增量文本；超出渲染上限时丢弃最旧内容并标记截断。
   *
   * 采用尾部窗口而非截断到上限：pip 的报错总在输出末尾，
   * 保留尾部才能让用户看到失败原因。
   */
  function append(chunk: string): void {
    if (!chunk) return
    const merged = text.value + chunk
    if (merged.length <= MAX_RENDER_CHARS) {
      text.value = merged
      return
    }
    truncated.value = true
    text.value = merged.slice(merged.length - MAX_RENDER_CHARS)
  }

  function parseSnapshot(result: unknown): LogSnapshot {
    if (!record(result) || typeof result.text !== 'string' || typeof result.build_id !== 'string'
      || typeof result.status !== 'string') throw new Error('Invalid wheelhouse log snapshot')
    return {
      buildId: result.build_id,
      status: result.status,
      totalSequences: Number.isSafeInteger(result.seq) ? Number(result.seq) : 0,
      truncated: result.truncated === true,
      text: result.text,
      errorMessage: typeof result.error_message === 'string' ? result.error_message : '',
    }
  }

  async function subscribe(
    serial: number,
    abort: AbortController,
    buildId: string,
    streamId: string,
    localStreamId: string,
  ): Promise<void> {
    const pluginId = sdk?.pluginId
    const httpClient = http
    if (!pluginId || !httpClient) return
    const stream = new PluginStreamClient(pluginId, streamId, {
      transport: 'sse',
      maxReconnectAttempts: 3,
      fetchTicket: async (): Promise<StreamTicket> => {
        const path = options.ticketPath()
        try {
          const ticket = unwrapTrainingApiPayload(await httpClient.post<unknown>(
            trainingEndpoints.envPresets.wheelhouseLogStreamTicket(path.presetId, path.versionId),
            {},
            { signal: abort.signal, timeout: 15000 },
          ))
          if (serial !== generation) throw new Error('Inactive wheelhouse log session')
          if (!record(ticket) || ticket.stream_id !== localStreamId
            || typeof ticket.url !== 'string' || !/^(?:https?:\/\/|\/)/.test(ticket.url)
            || hasUnsafeUrlCharacters(ticket.url)
            || typeof ticket.expires_at !== 'number' || !Number.isFinite(ticket.expires_at)
            || ticket.expires_at <= Date.now() / 1000) throw new Error('Invalid wheelhouse ticket')
          const url = new URL(ticket.url, window.location.origin)
          if (url.origin !== window.location.origin || !['http:', 'https:'].includes(url.protocol)
            || url.username || url.password || url.hash) throw new Error('Invalid wheelhouse ticket origin')
          return { url: url.href, expires_at: ticket.expires_at }
        } catch (error: unknown) {
          if (serial === generation) {
            // 构建在订阅前已完成时后端拒绝签票（404）：按终态处理并通知
            // 调用方刷新，不能记成权限错误让监听永久失效。
            if (trainingApiErrorStatus(error) === 404) {
              accessError.value = null
              status.value = 'closed'
              options.onFinished?.('closed')
            } else {
              rejectAccess(error)
            }
          }
          throw error
        }
      },
      onStatus: value => {
        if (serial !== generation) return
        status.value = value
        // 连接建立后补读一次快照，补齐「读快照 → 建连」之间产生的输出。
        // SSE 不保留历史，这个窗口内的增量只能靠重读快照找回。
        if (value === 'open') void catchUp(serial, abort, buildId)
        // 终态事件推送失败时，流关闭本身就是「构建已结束」的唯一信号，
        // 必须通知调用方刷新，否则卡片会一直显示「构建中」。
        if (value === 'closed' && terminal.value === null) options.onFinished?.('closed')
      },
    })
    client = stream
    stream.onEvent(event => {
      if (serial !== generation || event.stream_id !== streamId || !record(event.data)) return
      if (event.event_type === LOG_EVENT) {
        if (event.data.build_id !== buildId || typeof event.data.text !== 'string') return
        // 已由快照补齐的内容不重复追加。
        const seq = Number.isSafeInteger(event.seq) ? Number(event.seq) : 0
        if (seq && seq <= renderedSeq) return
        if (event.data.truncated === true) truncated.value = true
        append(event.data.text)
        if (seq) renderedSeq = seq
        return
      }
      if (event.event_type !== STATUS_EVENT) return
      if (event.data.build_id !== buildId) return
      const nextStatus = event.data.status
      if (typeof nextStatus !== 'string' || !TERMINAL_STATUSES.has(nextStatus)) return
      terminal.value = {
        status: nextStatus,
        errorMessage: typeof event.data.error_message === 'string' ? event.data.error_message : '',
      }
      snapshotStatus.value = nextStatus
      // 终态后不会再有增量，主动断开避免无意义重连。
      stream.close()
      options.onFinished?.(nextStatus)
    })
    await stream.connect()
  }

  /**
   * 补读快照，找回「读快照 → SSE 建连」窗口内产生的输出。
   *
   * 快照返回的是从构建开始累积的完整正文与已推送事件数（seq）。
   * 只有当快照比本地渲染更靠前时才用其正文覆盖并同步 seq 基线；
   * 失败一律静默，实时流仍在工作，不能因补读失败中断日志显示。
   *
   * SSE 每次重连都会再次触发，因此用 catchingUp 互斥：并发补读会让
   * 较旧的响应覆盖较新的正文。
   */
  async function catchUp(serial: number, abort: AbortController, buildId: string): Promise<void> {
    const httpClient = http
    if (!httpClient || options.loadSnapshot === false || catchingUp) return
    catchingUp = true
    const path = options.ticketPath()
    try {
      const snapshot = parseSnapshot(unwrapTrainingApiPayload(await httpClient.get<unknown>(
        trainingEndpoints.envPresets.wheelhouseLog(path.presetId, path.versionId),
        { signal: abort.signal, timeout: 15000 },
      )))
      if (serial !== generation || abort.signal.aborted) return
      if (snapshot.buildId !== buildId) return
      // 快照不落后于本地渲染则无需覆盖（可能已由实时事件补齐）。
      if (snapshot.totalSequences <= renderedSeq) return
      text.value = snapshot.text.slice(0, MAX_RENDER_CHARS)
      if (snapshot.truncated || snapshot.text.length > MAX_RENDER_CHARS) truncated.value = true
      renderedSeq = snapshot.totalSequences
    } catch {
      // 补读失败不影响实时流。
    } finally {
      catchingUp = false
    }
  }

  async function load(): Promise<void> {    const serial = ++generation
    controller?.abort()
    client?.close()
    const abort = new AbortController()
    controller = abort
    resetState()

    const build = options.buildId.value
    const current = () => serial === generation
      && build === options.buildId.value
      && !abort.signal.aborted
      && options.enabled.value

    if (!options.enabled.value || !build) return
    if (!allowed.value) {
      accessError.value = 'denied'
      return
    }
    const pluginId = sdk?.pluginId
    if (!http || pluginId !== 'training-core') {
      historyFailed.value = true
      status.value = 'failed'
      return
    }

    // 纯终态监听（不需要日志正文）：直接订阅，不读快照。
    // 订阅前构建可能已经结束（后端拒绝签发票据 → 404）：此时视为终态，
    // 通知调用方回读一次列表即可，不能把它当成权限错误而永久失效。
    if (options.loadSnapshot === false) {
      const localStreamId = `wheelhouse/${build}`
      try {
        await subscribe(serial, abort, build, `plugin/training-core/${localStreamId}`, localStreamId)
      } catch (error: unknown) {
        if (!current()) return
        if (trainingApiErrorStatus(error) === 404) {
          // fetchTicket 已把 404 记成 accessError='missing'，这里覆盖为终态。
          accessError.value = null
          status.value = 'closed'
          options.onFinished?.('closed')
          return
        }
        status.value = 'failed'
      }
      return
    }

    loading.value = true
    let snapshot: LogSnapshot | null = null
    try {
      const path = options.ticketPath()
      snapshot = parseSnapshot(unwrapTrainingApiPayload(await http.get<unknown>(
        trainingEndpoints.envPresets.wheelhouseLog(path.presetId, path.versionId),
        { signal: abort.signal, timeout: 15000 },
      )))
      if (!current()) return
      text.value = snapshot.text.slice(0, MAX_RENDER_CHARS)
      if (snapshot.truncated || snapshot.text.length > MAX_RENDER_CHARS) truncated.value = true
      snapshotStatus.value = snapshot.status
      renderedSeq = snapshot.totalSequences
    } catch (error: unknown) {
      if (!current()) return
      if (!rejectAccess(error)) historyFailed.value = true
    } finally {
      if (current()) loading.value = false
    }

    if (!current() || accessError.value || !snapshot) return
    // 构建已结束：历史快照即全量，后端也会拒绝签发票据。
    if (TERMINAL_STATUSES.has(snapshot.status)) {
      status.value = 'closed'
      return
    }
    const localStreamId = `wheelhouse/${build}`
    try {
      await subscribe(serial, abort, build, `plugin/training-core/${localStreamId}`, localStreamId)
    } catch (error: unknown) {
      if (!current()) return
      // 竞态：读到快照时仍是进行中，订阅前构建已完成（后端拒绝签票 404）。
      // 按终态处理并通知调用方刷新，不能当成权限错误。
      if (trainingApiErrorStatus(error) === 404) {
        accessError.value = null
        status.value = 'closed'
        options.onFinished?.('closed')
      }
    }
  }

  function retry(): void {
    if (!loading.value && status.value !== 'connecting') void load()
  }

  watch(
    [options.buildId, options.enabled],
    () => { void load() },
    { immediate: true, flush: 'sync' },
  )
  onBeforeUnmount(() => {
    generation++
    controller?.abort()
    client?.close()
  })

  return {
    text,
    truncated,
    loading,
    historyFailed,
    accessError,
    status,
    terminal,
    finished,
    retry,
    load,
  }
}
