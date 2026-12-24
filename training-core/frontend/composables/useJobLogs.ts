import { computed, inject, onBeforeUnmount, ref, shallowRef, watch, type Ref } from 'vue'
import { PluginStreamClient, type PluginStreamClientStatus, type StreamTicket } from '@tenon/plugin-sdk'
import { trainingApiErrorStatus, unwrapTrainingApiPayload, useTrainingApi, type TrainingHttpClient } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { JobLogBuffer, type JobLogLine } from './jobLogBuffer.ts'
import { hasUnsafeUrlCharacters } from './urlCharacters.ts'

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function useJobLogs(jobId: Ref<string>, finished: Readonly<Ref<boolean>> = ref(false)) {
  const http = inject<TrainingHttpClient | null>('httpClient', null)
  const sdk = inject<{ pluginId?: string | null } | null>('pluginSDK', null)
  const { hasPermission } = useTrainingApi()
  const allowed = computed(() => hasPermission('plugin.training-core.job.read'))
  const lines = ref<string[]>([]), records = shallowRef<JobLogLine[]>([]), loading = ref(false), historyFailed = ref(false)
  const truncated = ref(false)
  const cleared = ref(false)
  const status = ref<PluginStreamClientStatus>('idle')
  const accessError = ref<'denied' | 'missing' | null>(null)
  const buffer = new JobLogBuffer()
  let generation = 0, controller: AbortController | null = null, client: PluginStreamClient | null = null

  let frame: number | undefined, fallback: ReturnType<typeof setTimeout> | undefined
  function cancelPublish(): void {
    if (frame !== undefined) cancelAnimationFrame(frame)
    if (fallback !== undefined) clearTimeout(fallback)
    frame = undefined; fallback = undefined
  }
  function publish(): void {
    cancelPublish()
    const view = buffer.snapshotWithSource()
    truncated.value ||= view.truncated
    lines.value = view.lines
    records.value = view.records
    if (view.lines.length) cleared.value = false
  }
  function append(text: string, offset: number, stream: 'stdout' | 'stderr', preparation = false): void {
    if (!buffer.append(text, offset, stream, preparation) || fallback !== undefined) return
    // No polling delay: coalesce event bursts to one browser paint, with a
    // bounded fallback when the tab is hidden and animation frames are paused.
    if (typeof requestAnimationFrame === 'function') frame = requestAnimationFrame(publish)
    fallback = setTimeout(publish, 100)
  }

  function rejectAccess(error: unknown): boolean {
    const code = trainingApiErrorStatus(error)
    if (code !== 401 && code !== 403 && code !== 404) return false
    cancelPublish()
    accessError.value = code === 404 ? 'missing' : 'denied'
    lines.value = []; records.value = []
    buffer.reset()
    truncated.value = false
    client?.close()
    return true
  }

  async function load(reset: boolean): Promise<void> {
    const serial = ++generation, id = jobId.value
    controller?.abort()
    client?.close()
    const abort = new AbortController()
    controller = abort
    const current = () => serial === generation && id === jobId.value && !abort.signal.aborted && allowed.value
    if (reset) { cancelPublish(); lines.value = []; records.value = []; buffer.reset(); truncated.value = false; cleared.value = false }
    accessError.value = null
    historyFailed.value = false
    status.value = 'idle'
    if (!allowed.value) { accessError.value = 'denied'; status.value = 'closed'; loading.value = false; return }
    if (!id || !http || sdk?.pluginId !== 'training-core') { historyFailed.value = true; status.value = 'failed'; loading.value = false; return }
    const historyHttp = http
    let reading = false, readAgain = false
    async function readHistory(): Promise<void> {
      if (!current() || accessError.value) return
      if (reading) { readAgain = true; return }
      reading = true
      try {
        do {
          readAgain = false
          loading.value = true
          try {
            const result = unwrapTrainingApiPayload(await historyHttp.get<unknown>(trainingEndpoints.jobs.logs(id, 'all'), { signal: abort.signal, timeout: 15000 }))
            if (!current()) return
            if (!record(result) || result.job_id !== id || result.stream !== 'all' || !Array.isArray(result.chunks)) throw new Error('Invalid log history')
            const chunks = result.chunks.map((chunk: unknown) => {
              if (!record(chunk) || typeof chunk.text !== 'string' || chunk.available !== true || (chunk.stream !== 'stdout' && chunk.stream !== 'stderr') || !Number.isSafeInteger(chunk.offset) || Number(chunk.offset) < 0 || !Number.isSafeInteger(chunk.seq) || Number(chunk.seq) < 0) throw new Error('Invalid log chunk')
              return { text: chunk.text, offset: Number(chunk.seq), stream: chunk.stream as 'stdout' | 'stderr', preparation: chunk.preparation === true && chunk.preparation_kind === 'stage' }
            })
            historyFailed.value = false
            if (result.truncated === true) truncated.value = true
            let changed = false
            for (const chunk of chunks) changed = buffer.append(chunk.text, chunk.offset, chunk.stream, chunk.preparation) || changed
            if (changed || fallback !== undefined) publish()
          } catch (error: unknown) {
            if (current() && !rejectAccess(error)) historyFailed.value = true
          } finally {
            if (current()) loading.value = false
          }
        } while (readAgain && current() && !accessError.value)
      } finally { reading = false }
    }
    await readHistory()
    if (!current() || accessError.value) return
    if (finished.value) { status.value = 'closed'; return }
    const localStreamId = `jobs/${id}/all`
    const streamId = `plugin/${sdk.pluginId}/${localStreamId}`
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
        if (value === 'open') void readHistory()
      },
    })
    client = stream
    stream.onEvent(event => {
      if (!current() || event.stream_id !== streamId || event.event_type !== 'training.log.chunk' || !record(event.data)
        || event.data.job_id !== id || (event.data.stream !== 'stdout' && event.data.stream !== 'stderr')) return
      const text = event.data.text
      const offset = event.data.offset
      const sequence = event.data.seq
      if (typeof text === 'string' && Number.isSafeInteger(offset) && Number(offset) >= 0 && Number.isSafeInteger(sequence) && Number(sequence) >= 0 && event.seq === sequence) append(text, Number(sequence), event.data.stream, event.data.preparation === true && event.data.preparation_kind === 'stage')
    })
    await stream.connect()
  }

  function retry(): void { if (!loading.value && status.value !== 'connecting') void load(false) }
  function clear(): void { cancelPublish(); buffer.clear(); lines.value = []; records.value = []; truncated.value = false; cleared.value = true }
  watch([jobId, allowed, finished], ([id, access], previous) => {
    loading.value = false
    void load(!previous || id !== previous[0] || access !== previous[1])
  }, { immediate: true, flush: 'sync' })
  onBeforeUnmount(() => { cancelPublish(); generation++; controller?.abort(); client?.close(); buffer.reset(); lines.value = []; records.value = [] })
  return { lines, records, loading, historyFailed, status, accessError, truncated, cleared, retry, clear }
}
