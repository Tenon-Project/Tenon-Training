import type { LogPage, LogQuery, LogSearchUpdate, LogLine } from '@tenon/plugin-ui'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { trainingApiErrorStatus, unwrapTrainingApiPayload, type TrainingHttpClient } from './useTrainingApi.ts'
import { parseBusinessLogPage } from './trainingLogViewerSource.ts'

const MAX_FRAME_CHARS = 4 * 1024 * 1024
const MAX_HITS = 1000
const MAX_HIT_BYTES = 8 * 1024 * 1024
const validStates = ['queued', 'running', 'completed', 'cancelled', 'failed'] as const

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid log search response')
  return value as Record<string, unknown>
}
function decimal(value: unknown): string {
  if (typeof value !== 'string' || !/^(0|[1-9]\d*)$/.test(value)) throw new Error('Invalid log search progress')
  return value
}
function active(signal: AbortSignal): void {
  if (signal.aborted) throw new DOMException('Search cancelled', 'AbortError')
}

/** Decode bounded SSE frames from the host-authenticated fetch adapter. */
export async function readLogSearchStream(
  stream: ReadableStream<Uint8Array>,
  signal: AbortSignal,
  onFrame: (id: number, event: string, data: Record<string, unknown>) => boolean | void,
): Promise<boolean> {
  const reader = stream.getReader()
  const decoder = new TextDecoder()
  let buffer = '', event = '', eventId = '', data: string[] = [], frameChars = 0
  const abort = () => { void reader.cancel().catch(() => {}) }
  signal.addEventListener('abort', abort, { once: true })
  function push(text: string): boolean {
    buffer += text
    for (;;) {
      const split = buffer.indexOf('\n')
      if (split < 0) {
        if (buffer.length + frameChars > MAX_FRAME_CHARS) throw new Error('Log search frame exceeds limit')
        return false
      }
      const line = buffer.slice(0, split).replace(/\r$/, '')
      buffer = buffer.slice(split + 1)
      frameChars += line.length + 1
      if (frameChars > MAX_FRAME_CHARS) throw new Error('Log search frame exceeds limit')
      if (!line) {
        if (data.length) {
          if (!/^\d+$/.test(eventId) || !Number.isSafeInteger(Number(eventId)) || !['matches','progress','done'].includes(event)) throw new Error('Invalid log search event')
          const terminal = onFrame(Number(eventId), event, record(JSON.parse(data.join('\n'))))
          if (terminal) return true
        }
        event = ''; eventId = ''; data = []; frameChars = 0
      } else if (line.startsWith('id:')) eventId = line.slice(3).trim()
      else if (line.startsWith('event:')) event = line.slice(6).trim()
      else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''))
    }
  }
  try {
    for (;;) {
      active(signal)
      const chunk = await reader.read()
      active(signal)
      if (chunk.done) return push(decoder.decode())
      if (push(decoder.decode(chunk.value, { stream: true }))) return true
    }
  } finally {
    signal.removeEventListener('abort', abort)
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

export async function searchTrainingLogs(input: {
  http: TrainingHttpClient
  jobId: string
  executionId?: string
  query: LogQuery & { keyword: string }
  signal: AbortSignal
  onUpdate: (update: LogSearchUpdate) => void
}): Promise<LogPage> {
  const { http, jobId, executionId, query, signal, onUpdate } = input
  const stream = query.stream === 'stdout' || query.stream === 'stderr' ? query.stream : undefined
  active(signal)
  const response = record(unwrapTrainingApiPayload(await http.get(
    trainingEndpoints.jobs.searchLogs(jobId, { keyword: query.keyword, stream: stream || 'all', exec_handle_id: executionId || undefined, limit: query.limit, direction: 'newer' }),
    { signal, timeout: 30000, suppressErrorToast: true },
  )))
  active(signal)
  if (response.async_required !== true) return parseBusinessLogPage(response)
  if (typeof response.resume_token !== 'string' || !response.resume_token) throw new Error('Missing search continuation')
  const create = record(unwrapTrainingApiPayload(await http.post(
    trainingEndpoints.jobs.logSearchCreate(jobId),
    { execution_id: executionId || '', stream: stream || null, keyword: query.keyword, direction: 'newer', limit: query.limit, resume_token: response.resume_token },
    { signal, timeout: 30000, headers: { 'Idempotency-Key': crypto.randomUUID() }, suppressErrorToast: true },
  )))
  if (typeof create.search_id !== 'string' || !/^[0-9a-f]{32}$/.test(create.search_id) || typeof create.backend_epoch !== 'string' || typeof create.as_of !== 'string') throw new Error('Invalid search handle')
  const id = create.search_id
  const hits: LogLine[] = []
  const keys = new Set<string>()
  const encoder = new TextEncoder()
  let storedBytes = 0, truncated = false, last = 0, terminal = false
  let result: LogPage | null = null
  let previousScanned = 0n, previousMatched = 0n
  const cancel = async () => {
    try { await http.delete(trainingEndpoints.jobs.logSearchCancel(jobId, id), { timeout: 5000, suppressErrorToast: true }) } catch { /* The server also expires its bounded lease. */ }
  }
  try {
    for (let attempt = 0; attempt < 3 && !terminal; attempt++) {
      active(signal)
      try {
        const raw = await http.get<unknown>(trainingEndpoints.jobs.logSearchEvents(jobId, id), {
          adapter: 'fetch', responseType: 'stream', headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(last) },
          signal, timeout: 65000, suppressErrorToast: true,
        })
        if (!raw || typeof (raw as ReadableStream).getReader !== 'function') throw new Error('Invalid log search stream')
        if (signal.aborted) {
          await (raw as ReadableStream<Uint8Array>).cancel().catch(() => {})
          active(signal)
        }
        await readLogSearchStream(raw as ReadableStream<Uint8Array>, signal, (eventId, event, data) => {
          active(signal)
          if (data.search_id !== id) throw new Error('Search resource mismatch')
          if (eventId <= last) return false
          if (eventId !== last + 1 || typeof data.state !== 'string' || !validStates.includes(data.state as typeof validStates[number])) throw new Error('Invalid search event sequence')
          const scannedBytes = decimal(data.scanned_bytes), matched = decimal(data.matched)
          const totalBytes = data.total_bytes === null ? null : decimal(data.total_bytes)
          if (BigInt(scannedBytes) < previousScanned || BigInt(matched) < previousMatched) throw new Error('Search progress regressed')
          previousScanned = BigInt(scannedBytes); previousMatched = BigInt(matched)
          const page = parseBusinessLogPage({ items: data.items, backend_epoch: create.backend_epoch, as_of: create.as_of, next_cursor: data.next_cursor ?? null, coverage: data.coverage, history_status: data.history_status })
          const added: LogLine[] = []
          for (const hit of page.items) {
            if (keys.has(hit.key)) continue
            const size = encoder.encode(hit.text).length
            if (hits.length >= MAX_HITS || storedBytes + size > MAX_HIT_BYTES) { truncated = true; continue }
            storedBytes += size; keys.add(hit.key); hits.push(hit); added.push(hit)
          }
          last = eventId
          const state = data.state as LogSearchUpdate['state']
          onUpdate({ state, added, scannedBytes, totalBytes, matched, errorCode: typeof data.error_code === 'string' ? data.error_code : undefined })
          if (event === 'done') {
            terminal = true
            if (state !== 'completed') throw new Error(typeof data.error_code === 'string' ? data.error_code : 'Log search did not complete')
            result = { ...page, items: hits, coverage: truncated ? 'partial' : page.coverage }
            return true
          }
          return false
        })
      } catch (error: unknown) {
        if (signal.aborted || terminal || [401,403,404].includes(trainingApiErrorStatus(error) || 0) || attempt === 2) throw error
      }
    }
    if (!terminal || !result) throw new Error('Log search ended without a terminal event')
    return result
  } finally {
    if (!terminal) await cancel()
  }
}
