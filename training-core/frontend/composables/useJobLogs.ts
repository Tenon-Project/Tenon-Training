import { computed, inject, onBeforeUnmount, ref, shallowRef, watch, type Ref } from 'vue'
import { PluginStreamClient, type PluginStreamClientStatus, type StreamTicket } from '@tenon/plugin-sdk'
import { trainingApiErrorStatus, unwrapTrainingApiPayload, useTrainingApi, type TrainingHttpClient } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { JobLogBuffer, type JobLogLine } from './jobLogBuffer.ts'
import { hasUnsafeUrlCharacters } from './urlCharacters.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

const PAGE_SIZE = 1000
const OLDER_PAGE_SIZE = 1000
const CATCHUP_PAGE_SIZE = 200
const PAGE_BYTES = 4 * 1024 * 1024
const CATCHUP_MIN_INTERVAL_MS = 800
const TERMINAL_DRAIN_MS = 2500

type LogChunk = { text: string; offset: number; stream: 'stdout' | 'stderr'; preparation: boolean; executionId?: string; gapSize?: number }
type HistoryDirection = 'latest' | 'before' | 'after'
type HistoryPage = { chunks: LogChunk[]; cursor: number | null; hasMore: boolean; paginated: boolean; truncated: boolean; viewerContract: boolean; viewerHistory: unknown; viewerCoverage: unknown; viewerExecutions: unknown; viewerGap: boolean }

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
function executionHandle(value: unknown): string | undefined {
  return typeof value === 'string' && /^[A-Za-z0-9._:-]{1,160}$/.test(value) ? value : undefined
}
function sequence(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}
function parseHistory(value: unknown, id: string, direction: HistoryDirection, cursor: number | undefined, maxPageSize: number, unavailableText: string, gapText: (size: number) => string): HistoryPage {
  if (!record(value) || value.job_id !== id || value.stream !== 'all' || !Array.isArray(value.chunks)) throw new Error('Invalid log history')
  const chunks = value.chunks.map((chunk: unknown): LogChunk => {
    if (!record(chunk) || typeof chunk.text !== 'string' || typeof chunk.available !== 'boolean' ||
      (chunk.stream !== 'stdout' && chunk.stream !== 'stderr') || !sequence(chunk.offset) || !sequence(chunk.seq)) throw new Error('Invalid log chunk')
    const gap = chunk.record_type === 'gap'
    if (gap && (!chunk.available || chunk.text !== '' || !sequence(chunk.gap_size) || chunk.gap_size === 0)) throw new Error('Invalid gap metadata')
    const text = gap ? gapText(chunk.gap_size as number) : chunk.available ? chunk.text : unavailableText
    return { text, offset: chunk.seq, stream: chunk.stream, preparation: chunk.available && chunk.preparation === true && chunk.preparation_kind === 'stage', executionId: executionHandle(chunk.exec_handle_id), gapSize: gap ? chunk.gap_size as number : undefined }
  })
  for (let i = 1; i < chunks.length; i++) {
    if (chunks[i]!.offset <= chunks[i - 1]!.offset) throw new Error('Invalid log sequence order')
  }
  const contract = { viewerContract: value.log_viewer_contract === 1, viewerHistory: value.history_status, viewerCoverage: value.coverage, viewerExecutions: value.log_viewer_executions, viewerGap: value.log_viewer_gap === true }
  const paginated = typeof value.has_more === 'boolean'
  if (!paginated) {
    if (direction !== 'latest') throw new Error('Missing log history cursor')
    return { chunks, cursor: null, hasMore: false, paginated: false, truncated: value.truncated === true, ...contract }
  }
  if (chunks.length > maxPageSize) throw new Error('Invalid log page size')
  if (direction === 'before' && chunks.some(chunk => cursor === undefined || chunk.offset >= cursor) ||
      direction === 'after' && chunks.some(chunk => cursor === undefined || chunk.offset <= cursor)) throw new Error('Invalid log page bounds')
  const next = direction === 'after' ? value.next_after_seq : value.next_before_seq
  const expected = direction === 'after' ? chunks.at(-1)?.offset : chunks[0]?.offset
  if (value.has_more ? !sequence(next) || next !== expected : next !== null) throw new Error('Invalid log history continuation')
  return { chunks, cursor: value.has_more ? next as number : null, hasMore: value.has_more as boolean, paginated, truncated: value.truncated === true, ...contract }
}

export function useJobLogs(jobId: Ref<string>, finished: Readonly<Ref<boolean>> = ref(false), executionFilter: Readonly<Ref<string>> = ref('')) {
  const http = inject<TrainingHttpClient | null>('httpClient', null)
  const sdk = inject<{ pluginId?: string | null } | null>('pluginSDK', null)
  const { hasPermission } = useTrainingApi()
  const { t } = useTrainingI18n()
  const allowed = computed(() => hasPermission('plugin.training-core.job.read'))
  const lines = ref<string[]>([]), records = shallowRef<JobLogLine[]>([])
  const initialLoading = ref(false), olderLoading = ref(false), catchupLoading = ref(false)
  const loading = computed(() => initialLoading.value || olderLoading.value || catchupLoading.value)
  const initialFailed = ref(false), olderFailed = ref(false), catchupFailed = ref(false)
  const historyFailed = computed(() => initialFailed.value || olderFailed.value || catchupFailed.value)
  const hasOlder = ref(false), truncated = ref(false), cleared = ref(false)
  const status = ref<PluginStreamClientStatus>('idle')
  const accessError = ref<'denied' | 'missing' | null>(null)
  const viewerContract = ref(false)
  const viewerHistory = shallowRef<unknown>()
  const viewerCoverage = shallowRef<unknown>()
  const viewerExecutions = shallowRef<unknown>()
  const viewerGap = ref(false)
  const buffer = new JobLogBuffer()
  let generation = 0, controller: AbortController | null = null, client: PluginStreamClient | null = null
  let olderCursor: number | null = null, earliestLoaded: number | null = null, confirmed = -1
  let initialReady = false, paginationSupported = false, clearedWindow = false, clearVersion = 0
  let olderAction: (() => Promise<void>) | null = null
  let catchupAction: ((immediate?: boolean) => void) | null = null
  let catchupTimer: ReturnType<typeof setTimeout> | undefined
  let terminalCloseTimer: ReturnType<typeof setTimeout> | undefined
  let lastCatchupAt = 0

  let frame: number | undefined, fallback: ReturnType<typeof setTimeout> | undefined
  function cancelPublish(): void {
    if (frame !== undefined) cancelAnimationFrame(frame)
    if (fallback !== undefined) clearTimeout(fallback)
    frame = undefined; fallback = undefined
  }
  function cancelTimers(): void {
    if (catchupTimer !== undefined) { clearTimeout(catchupTimer); catchupTimer = undefined }
    if (terminalCloseTimer !== undefined) { clearTimeout(terminalCloseTimer); terminalCloseTimer = undefined }
  }
  function publish(): void {
    cancelPublish()
    const view = buffer.snapshotWithSource()
    truncated.value ||= view.truncated
    lines.value = view.lines
    records.value = view.records
    if (view.lines.length) cleared.value = false
    const first = buffer.firstSequence
    if (!clearedWindow && paginationSupported && view.truncated && first !== null && earliestLoaded !== null && first > earliestLoaded) {
      earliestLoaded = first
      olderCursor = first
      hasOlder.value = true
    }
  }
  function append(chunk: LogChunk): void {
    if (!buffer.append(chunk.text, chunk.offset, chunk.stream, chunk.preparation, chunk.executionId, chunk.gapSize) || fallback !== undefined) return
    if (typeof requestAnimationFrame === 'function') frame = requestAnimationFrame(publish)
    fallback = setTimeout(publish, 100)
  }
  function appendPage(page: HistoryPage, retain: boolean): void {
    if (retain) buffer.retainHistoryPage(page.chunks)
    let changed = false
    for (const chunk of page.chunks) changed = buffer.append(chunk.text, chunk.offset, chunk.stream, chunk.preparation, chunk.executionId, chunk.gapSize) || changed
    if (changed || fallback !== undefined) publish()
  }

  function rejectAccess(error: unknown): boolean {
    const code = trainingApiErrorStatus(error)
    if (code !== 401 && code !== 403 && code !== 404) return false
    cancelPublish(); cancelTimers()
    accessError.value = code === 404 ? 'missing' : 'denied'
    controller?.abort()
    client?.close()
    client = null
    status.value = 'closed'
    lines.value = []; records.value = []
    buffer.reset()
    hasOlder.value = false; olderCursor = null; earliestLoaded = null; initialReady = false
    initialLoading.value = false; olderLoading.value = false; catchupLoading.value = false
    truncated.value = false
    return true
  }

  async function load(reset: boolean, resetMetadata = reset): Promise<void> {
    const serial = ++generation, id = jobId.value, execution = executionFilter.value
    cancelTimers()
    controller?.abort()
    client?.close()
    client = null
    const abort = new AbortController()
    controller = abort
    const current = () => serial === generation && id === jobId.value && execution === executionFilter.value && !abort.signal.aborted && allowed.value
    olderAction = null
    catchupAction = null
    initialLoading.value = false; olderLoading.value = false; catchupLoading.value = false
    if (reset) {
      cancelPublish(); lines.value = []; records.value = []; buffer.reset()
      truncated.value = false; cleared.value = false; clearedWindow = false
      if (resetMetadata) { viewerContract.value = false; viewerExecutions.value = undefined }
      viewerHistory.value = undefined; viewerCoverage.value = undefined; viewerGap.value = false
      hasOlder.value = false; olderCursor = null; earliestLoaded = null; confirmed = -1
      initialReady = false; paginationSupported = false; clearVersion++; lastCatchupAt = 0
      olderFailed.value = false
    }
    accessError.value = null
    initialFailed.value = false; catchupFailed.value = false
    status.value = 'idle'
    if (!allowed.value) { accessError.value = 'denied'; status.value = 'closed'; return }
    if (!id || !http || sdk?.pluginId !== 'training-core') { initialFailed.value = true; status.value = 'failed'; return }
    const historyHttp = http
    const liveSequences = new Set<number>()
    let catchupRequested = false

    function confirmLive(): void {
      for (const seq of liveSequences) if (seq <= confirmed) liveSequences.delete(seq)
      while (liveSequences.delete(confirmed + 1)) confirmed++
    }

    async function requestPage(direction: HistoryDirection, cursor?: number, limit = PAGE_SIZE): Promise<HistoryPage> {
      const params = { limit, max_bytes: PAGE_BYTES, exec_handle_id: execution || undefined,
        before_seq: direction === 'before' ? cursor : undefined,
        after_seq: direction === 'after' ? cursor : undefined }
      const result = unwrapTrainingApiPayload(await historyHttp.get<unknown>(
        trainingEndpoints.jobs.logs(id, 'all', params), { signal: abort.signal, timeout: 30000 }))
      const page = parseHistory(result, id, direction, cursor, limit, t('training_core.log.unavailableChunk', '[该段日志暂不可用]') + '\n', size => t('training_core.log.gapBytes', '[未采集 {count} 字节日志]', { count: size }))
      if (current() && page.viewerGap) { viewerGap.value = true; viewerHistory.value = 'incomplete'; viewerCoverage.value = 'partial' }
      return page
    }

    function scheduleCatchup(immediate = false): void {
      if (!current() || !initialReady || accessError.value) {
        catchupRequested = true
        return
      }
      if (catchupLoading.value) {
        catchupRequested = true
        return
      }
      const elapsed = Date.now() - lastCatchupAt
      const delay = immediate || lastCatchupAt === 0 ? 0 : Math.max(0, CATCHUP_MIN_INTERVAL_MS - elapsed)
      if (delay <= 0) {
        if (catchupTimer !== undefined) { clearTimeout(catchupTimer); catchupTimer = undefined }
        void runCatchup()
        return
      }
      catchupRequested = true
      if (catchupTimer !== undefined) return
      catchupTimer = setTimeout(() => {
        catchupTimer = undefined
        if (current() && catchupRequested) void runCatchup()
      }, delay)
    }

    async function runCatchup(): Promise<void> {
      if (!current() || !initialReady || catchupLoading.value || accessError.value) return
      catchupLoading.value = true
      catchupFailed.value = false
      catchupRequested = false
      lastCatchupAt = Date.now()
      try {
        if (!paginationSupported) {
          // Older Panels do not expose cursor metadata. Keep their bounded latest-page refresh.
          const page = await requestPage('latest')
          if (current()) appendPage(page, false)
          return
        }
        let cursor = confirmed
        for (;;) {
          const page = await requestPage('after', cursor, CATCHUP_PAGE_SIZE)
          if (!current()) return
          appendPage(page, false)
          confirmed = Math.max(confirmed, page.chunks.at(-1)?.offset ?? cursor)
          confirmLive()
          if (!page.hasMore || page.cursor === null) break
          cursor = page.cursor
        }
      } catch (error: unknown) {
        if (current() && !rejectAccess(error)) catchupFailed.value = true
      } finally {
        if (current()) {
          catchupLoading.value = false
          if (catchupRequested && !catchupFailed.value) scheduleCatchup(false)
        }
      }
    }

    catchupAction = scheduleCatchup

    async function initial(): Promise<void> {
      initialLoading.value = true
      initialFailed.value = false
      const version = clearVersion
      try {
        const page = await requestPage('latest')
        if (!current()) return
        paginationSupported = page.paginated
        if (!execution) { viewerContract.value = page.viewerContract; viewerExecutions.value = page.viewerExecutions }
        viewerHistory.value = viewerGap.value ? 'incomplete' : page.viewerHistory; viewerCoverage.value = viewerGap.value ? 'partial' : page.viewerCoverage
        if (version === clearVersion && !clearedWindow) {
          olderCursor = page.cursor
          earliestLoaded = page.chunks[0]?.offset ?? null
          hasOlder.value = page.hasMore
        }
        confirmed = Math.max(confirmed, page.chunks.at(-1)?.offset ?? -1)
        appendPage(page, false)

        initialReady = true
        confirmLive()
        if (catchupRequested) scheduleCatchup(true)
      } catch (error: unknown) {
        if (current() && !rejectAccess(error)) initialFailed.value = true
      } finally {
        if (current()) initialLoading.value = false
      }
    }

    olderAction = async () => {
      if (!current() || !initialReady || olderLoading.value || !hasOlder.value || olderCursor === null || clearedWindow) return
      const cursor = olderCursor, version = clearVersion
      olderLoading.value = true; olderFailed.value = false
      try {
        const page = await requestPage('before', cursor, OLDER_PAGE_SIZE)
        if (!current() || version !== clearVersion) return
        olderCursor = page.cursor; hasOlder.value = page.hasMore
        earliestLoaded = page.chunks[0]?.offset ?? earliestLoaded
        appendPage(page, true)
      } catch (error: unknown) {
        if (current() && version === clearVersion && !rejectAccess(error)) olderFailed.value = true
      } finally {
        if (current()) olderLoading.value = false
      }
    }

    // The tail page and authenticated SSE are independent, so actual live events can
    // render immediately; the first connection then fills the persisted sequence gap.
    if (!initialReady) void initial()
    else scheduleCatchup(true)
    if (finished.value) {
      status.value = 'closed'
      return
    }
    const localStreamId = `jobs/${id}/all`, streamId = `plugin/${sdk.pluginId}/${localStreamId}`
    const stream = new PluginStreamClient(sdk.pluginId, streamId, {
      transport: 'sse',
      fetchTicket: async (): Promise<StreamTicket> => {
        try {
          const ticket = unwrapTrainingApiPayload(await http.post<unknown>(trainingEndpoints.jobs.logStreamTicket(id), { stream: 'all' }, { signal: abort.signal, timeout: 15000 }))
          if (!current()) throw new Error('Inactive log session')
          if (!record(ticket) || ticket.stream_id !== localStreamId || typeof ticket.url !== 'string' || !/^(?:https?:\/\/|\/)/.test(ticket.url)
            || hasUnsafeUrlCharacters(ticket.url) || typeof ticket.expires_at !== 'number' || !Number.isFinite(ticket.expires_at)
            || ticket.expires_at <= Date.now() / 1000) throw new Error('Invalid log ticket')
          const url = new URL(ticket.url, window.location.origin)
          if (url.origin !== window.location.origin || !['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.hash) throw new Error('Invalid log origin')
          return { url: url.href, expires_at: ticket.expires_at }
        } catch (error: unknown) {
          if (current()) rejectAccess(error)
          throw error
        }
      },
      onStatus: value => {
        if (!current()) return
        status.value = value
        if (value === 'open') { catchupRequested = true; scheduleCatchup(true) }
      },
    })
    client = stream
    stream.onEvent(event => {
      if (!current() || event.stream_id !== streamId || event.event_type !== 'training.log.chunk' || !record(event.data)
        || event.data.job_id !== id || (event.data.stream !== 'stdout' && event.data.stream !== 'stderr')) return
      const { text, offset, seq } = event.data
      if (typeof text !== 'string' || !sequence(offset) || !sequence(seq) || event.seq !== seq) return
      const handle = executionHandle(event.data.exec_handle_id)
      if (execution && handle !== execution) return
      const executionSeq = event.data.execution_seq
      if (execution && !sequence(executionSeq)) { scheduleCatchup(false); return }
      const logicalSeq = execution ? executionSeq as number : seq
      const gap = event.data.record_type === 'gap'
      const gapSize = event.data.gap_size
      if (gap && (text !== '' || !sequence(gapSize) || gapSize === 0)) { scheduleCatchup(false); return }
      if (gap) {
        viewerGap.value = true
        viewerHistory.value = 'incomplete'
        viewerCoverage.value = 'partial'
      }
      append({
        text: gap ? t('training_core.log.gapBytes', '[未采集 {count} 字节日志]', { count: gapSize as number }) : text,
        offset: logicalSeq, stream: event.data.stream,
        preparation: !gap && event.data.preparation === true && event.data.preparation_kind === 'stage',
        executionId: handle, gapSize: gap ? gapSize as number : undefined,
      })
      if (initialReady && paginationSupported) {
        if (logicalSeq > confirmed) liveSequences.add(logicalSeq)
        confirmLive()
        if (liveSequences.size && status.value === 'open') { catchupRequested = true; scheduleCatchup(false) }
      }
    })
    await stream.connect()
  }

  function scheduleTerminalDrain(): void {
    if (terminalCloseTimer !== undefined) return
    catchupAction?.(true)
    const activeSerial = generation
    terminalCloseTimer = setTimeout(() => {
      terminalCloseTimer = undefined
      if (activeSerial !== generation) return
      client?.close()
      client = null
      status.value = 'closed'
      catchupAction?.(true)
    }, TERMINAL_DRAIN_MS)
  }

  function loadOlder(): Promise<void> { return olderAction?.() ?? Promise.resolve() }
  function retry(): void {
    if (loading.value || status.value === 'connecting') return
    if (olderFailed.value) void loadOlder()
    else void load(false)
  }
  function clear(): void {
    cancelPublish(); buffer.clear(); lines.value = []; records.value = []; truncated.value = false
    cleared.value = true; clearedWindow = true; clearVersion++
    olderCursor = null; earliestLoaded = null; hasOlder.value = false; olderFailed.value = false
  }
  watch([jobId, allowed, finished, executionFilter], ([id, access, isFinished, execution], previous) => {
    const resetMetadata = !previous || id !== previous[0] || access !== previous[1]
    const reset = resetMetadata || execution !== previous?.[3]
    if (!reset && previous && isFinished && !previous[2] && client) {
      // Delay closing SSE on terminal transition so trailing error lines and final
      // metrics arrive before disconnecting, with a compensatory catchup.
      scheduleTerminalDrain()
      return
    }
    void load(reset, resetMetadata)
  }, { immediate: true, flush: 'sync' })
  onBeforeUnmount(() => { cancelPublish(); cancelTimers(); generation++; controller?.abort(); client?.close(); client = null; buffer.reset(); lines.value = []; records.value = [] })
  return { lines, records, loading, olderLoading, olderFailed, hasOlder, historyFailed, status, accessError, truncated, cleared, retry, clear, loadOlder, rejectAccess, viewerContract, viewerHistory, viewerCoverage, viewerExecutions, viewerGap }
}
