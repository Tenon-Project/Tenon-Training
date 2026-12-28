import { inject, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'
import { PluginStreamClient, type PluginStreamClientStatus, type StreamTicket } from '@tenon/plugin-sdk'
import { unwrapTrainingApiPayload, type TrainingHttpClient } from './useTrainingApi.ts'
import { hasUnsafeUrlCharacters } from './urlCharacters.ts'

const MIN_REFRESH_INTERVAL_MS = 2000

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.hidden === true
}

export interface TrainingRealtimeStreamOptions<TKind extends string> {
  /** 返回当前需要订阅的流配置；返回 null 时自动断开。 */
  target: Readonly<Ref<{
    ticketUrl: string
    expectedStreamId?: string
    eventType: string
    validateData?: (data: Record<string, unknown>) => boolean
  } | null>>
  active: Readonly<Ref<boolean>>
  kinds: readonly TKind[]
  onUpdate: (kind: TKind) => void
  onCatchup?: () => void
  /** 首次连接也核对当前状态，避免读取后、订阅前错过事件。 */
  onInitialOpen?: () => void
  minRefreshIntervalMs?: number
}

/**
 * 通用训练视图 SSE 实时订阅 Composable（用于实验详情、项目详情、项目列表）。
 *
 * - 严格校验票据同源、协议、非法字符、过期时间与 stream_id（若指定）；
 * - 按 kind 节流合并高频事件，避免并发刷新风暴；
 * - 页面不可见、目标失效或卸载时立即断开，切回前台或断线重连后自动补拉。
 */
export function useTrainingRealtimeStream<TKind extends string>(
  options: TrainingRealtimeStreamOptions<TKind>,
) {
  const http = inject<TrainingHttpClient | null>('httpClient', null)
  const sdk = inject<{ pluginId?: string | null } | null>('pluginSDK', null)

  const status = ref<PluginStreamClientStatus>('idle')
  const kindSet = new Set<string>(options.kinds)
  const subscribedKinds: TKind[] = [...new Set(options.kinds)]
  const minInterval = options.minRefreshIntervalMs ?? MIN_REFRESH_INTERVAL_MS

  let generation = 0
  let controller: AbortController | null = null
  let client: PluginStreamClient | null = null
  let throttleTimer: ReturnType<typeof setTimeout> | null = null
  const pendingKinds = new Set<TKind>()
  let lastDispatchedAt = 0
  let needsCatchupOnOpen = false

  function clearThrottle(): void {
    if (throttleTimer !== null) clearTimeout(throttleTimer)
    throttleTimer = null
    pendingKinds.clear()
  }

  function closeStream(): void {
    generation += 1
    clearThrottle()
    controller?.abort()
    controller = null
    client?.close()
    client = null
    status.value = 'closed'
  }

  function dispatchThrottled(kind: TKind): void {
    const now = Date.now()
    const elapsed = now - lastDispatchedAt
    if (elapsed >= minInterval && pendingKinds.size === 0) {
      clearThrottle()
      lastDispatchedAt = now
      options.onUpdate(kind)
      return
    }
    pendingKinds.add(kind)
    if (throttleTimer !== null) return
    throttleTimer = setTimeout(() => {
      const queued = [...pendingKinds]
      throttleTimer = null
      pendingKinds.clear()
      if (queued.length === 0 || !options.active.value || !options.target.value || isDocumentHidden()) return
      lastDispatchedAt = Date.now()
      for (const nextKind of queued) options.onUpdate(nextKind)
    }, Math.max(0, minInterval - elapsed))
  }

  function flushCatchup(): void {
    clearThrottle()
    lastDispatchedAt = Date.now()
    if (options.onCatchup) {
      options.onCatchup()
      return
    }
    for (const nextKind of subscribedKinds) options.onUpdate(nextKind)
  }

  async function connect(): Promise<void> {
    const target = options.target.value
    const pluginId = sdk?.pluginId || 'training-core'
    closeStream()
    if (!options.active.value || !target || !target.ticketUrl || isDocumentHidden()) {
      status.value = 'closed'
      return
    }
    if (!http || typeof http.post !== 'function') {
      status.value = 'failed'
      return
    }

    const serial = ++generation
    const abort = new AbortController()
    controller = abort
    const isCurrent = () =>
      serial === generation
      && options.active.value
      && options.target.value?.ticketUrl === target.ticketUrl
      && !isDocumentHidden()
      && !abort.signal.aborted

    let resolvedLocalStreamId = target.expectedStreamId || ''
    let resolvedFullStreamId = resolvedLocalStreamId ? `plugin/${pluginId}/${resolvedLocalStreamId}` : ''

    const fetchTicket = async (): Promise<StreamTicket> => {
      const raw = await http.post<unknown>(
        target.ticketUrl,
        {},
        { signal: abort.signal, timeout: 15000, suppressErrorToast: true },
      )
      const ticket = unwrapTrainingApiPayload(raw)
      if (!isCurrent()) throw new Error('Inactive realtime stream')
      if (
        !isRecord(ticket)
        || typeof ticket.stream_id !== 'string'
        || !ticket.stream_id.trim()
        || (target.expectedStreamId && ticket.stream_id.toLowerCase() !== target.expectedStreamId.toLowerCase())
        || typeof ticket.url !== 'string'
        || !/^(?:https?:\/\/|\/)/.test(ticket.url)
        || hasUnsafeUrlCharacters(ticket.url)
        || typeof ticket.expires_at !== 'number'
        || !Number.isFinite(ticket.expires_at)
        || ticket.expires_at <= Date.now() / 1000
      ) {
        throw new Error('Invalid realtime stream ticket')
      }
      const url = new URL(ticket.url, window.location.origin)
      if (
        url.origin !== window.location.origin
        || !['http:', 'https:'].includes(url.protocol)
        || url.username
        || url.password
        || url.hash
      ) {
        throw new Error('Invalid realtime stream origin')
      }
      resolvedLocalStreamId = ticket.stream_id
      resolvedFullStreamId = `plugin/${pluginId}/${resolvedLocalStreamId}`
      return { url: url.href, expires_at: ticket.expires_at }
    }

    let initialTicket: StreamTicket
    try {
      initialTicket = await fetchTicket()
    } catch {
      if (isCurrent()) status.value = 'failed'
      return
    }
    if (!isCurrent() || !resolvedFullStreamId) return

    let consumedInitial = false
    let opened = false
    const stream = new PluginStreamClient(pluginId, resolvedFullStreamId, {
      transport: 'sse',
      fetchTicket: async () => {
        if (!consumedInitial) {
          consumedInitial = true
          return initialTicket
        }
        return fetchTicket()
      },
      onStatus: nextStatus => {
        if (!isCurrent()) return
        if (nextStatus === 'reconnecting') {
          needsCatchupOnOpen = true
        } else if (nextStatus === 'failed') {
          if (needsCatchupOnOpen) {
            needsCatchupOnOpen = false
            flushCatchup()
          } else {
            needsCatchupOnOpen = true
          }
        } else if (nextStatus === 'open') {
          const initial = !opened
          opened = true
          if (needsCatchupOnOpen) {
            needsCatchupOnOpen = false
            flushCatchup()
          } else if (initial) {
            options.onInitialOpen?.()
          }
        }
        status.value = nextStatus
      },
    })

    client = stream
    stream.onEvent(event => {
      if (
        !isCurrent()
        || event.stream_id !== resolvedFullStreamId
        || event.event_type !== target.eventType
        || !isRecord(event.data)
        || typeof event.data.kind !== 'string'
        || !kindSet.has(event.data.kind)
      ) {
        return
      }
      if (target.validateData && !target.validateData(event.data)) {
        return
      }
      dispatchThrottled(event.data.kind as TKind)
    })

    try {
      await stream.connect()
    } catch {
      if (isCurrent()) {
        if (needsCatchupOnOpen) {
          needsCatchupOnOpen = false
          flushCatchup()
        } else {
          needsCatchupOnOpen = true
        }
        status.value = 'failed'
      }
    }
  }

  function onVisibilityChange(): void {
    if (isDocumentHidden()) {
      if (client) {
        needsCatchupOnOpen = true
        closeStream()
      }
    } else if (options.active.value && options.target.value) {
      needsCatchupOnOpen = true
      void connect()
    }
  }

  watch(
    [() => options.target.value?.ticketUrl ?? '', () => options.target.value?.expectedStreamId ?? '', options.active],
    ([url, , isActive]) => {
      needsCatchupOnOpen = false
      if (isActive && url && !isDocumentHidden()) {
        void connect()
      } else {
        closeStream()
      }
    },
    { immediate: true },
  )

  onMounted(() => {
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
  })

  onBeforeUnmount(() => {
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
    closeStream()
  })

  return {
    status,
    reconnect: connect,
    close: closeStream,
  }
}
