import { inject, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'
import { PluginStreamClient, type PluginStreamClientStatus, type StreamTicket } from '@tenon/plugin-sdk'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { unwrapTrainingApiPayload, type TrainingHttpClient } from './useTrainingApi.ts'
import { hasUnsafeUrlCharacters } from './urlCharacters.ts'
import { sameUuid } from '../utils/uuid.ts'

export type JobTelemetryKind = 'resource' | 'job_metric' | 'run_metric' | 'state' | 'timeline' | 'artifact'

const MIN_REFRESH_INTERVAL_MS = 1000

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function canonicalUuid(value: string): string {
  const raw = value.trim().toLowerCase()
  return /^[0-9a-f]{32}$/.test(raw)
    ? `${raw.slice(0, 8)}-${raw.slice(8, 12)}-${raw.slice(12, 16)}-${raw.slice(16, 20)}-${raw.slice(20)}`
    : raw
}

function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.hidden === true
}

/**
 * 订阅任务遥测 SSE 流（`jobs/<jobId>/telemetry`），在收到对应类型的
 * `training.telemetry.updated` 事件时节流触发刷新回调。
 *
 * 仅在 `active` 为 true、`jobId` 非空且页面可见时建立连接；切后台或卸载时自动释放，
 * 断线重连或切回前台时自动触发补拉，避免遗漏断连期间的新数据。
 */
export function useJobTelemetryStream(
  jobId: Ref<string>,
  active: Readonly<Ref<boolean>>,
  kinds: readonly JobTelemetryKind[],
  onUpdate: (kind: JobTelemetryKind) => void,
  options?: { minRefreshIntervalMs?: number },
) {
  const http = inject<TrainingHttpClient | null>('httpClient', null)
  const sdk = inject<{ pluginId?: string | null } | null>('pluginSDK', null)

  const status = ref<PluginStreamClientStatus>('idle')
  const kindSet = new Set<string>(kinds)
  const subscribedKinds: JobTelemetryKind[] = [...new Set(kinds)]
  const minInterval = Math.max(0, options?.minRefreshIntervalMs ?? MIN_REFRESH_INTERVAL_MS)

  let generation = 0
  let controller: AbortController | null = null
  let client: PluginStreamClient | null = null
  let throttleTimer: ReturnType<typeof setTimeout> | null = null
  const pendingKinds = new Set<JobTelemetryKind>()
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

  function dispatchThrottled(kind: JobTelemetryKind, immediate = false): void {
    const now = Date.now()
    const elapsed = now - lastDispatchedAt
    if (immediate) {
      const queued = [...new Set([...pendingKinds, kind])]
      clearThrottle()
      lastDispatchedAt = now
      for (const nextKind of queued) onUpdate(nextKind)
      return
    }
    if (elapsed >= minInterval && pendingKinds.size === 0) {
      clearThrottle()
      lastDispatchedAt = now
      onUpdate(kind)
      return
    }
    pendingKinds.add(kind)
    if (throttleTimer !== null) return
    throttleTimer = setTimeout(() => {
      const queued = [...pendingKinds]
      throttleTimer = null
      pendingKinds.clear()
      if (queued.length === 0 || !active.value || isDocumentHidden()) return
      lastDispatchedAt = Date.now()
      for (const nextKind of queued) onUpdate(nextKind)
    }, Math.max(0, minInterval - elapsed))
  }

  function flushCatchup(): void {
    const queued = [...new Set([...pendingKinds, ...subscribedKinds])]
    clearThrottle()
    lastDispatchedAt = Date.now()
    for (const nextKind of queued) onUpdate(nextKind)
  }

  async function connect(): Promise<void> {
    const rawId = jobId.value
    const id = canonicalUuid(rawId)
    const pluginId = sdk?.pluginId || 'training-core'
    closeStream()
    if (!active.value || !id || isDocumentHidden()) {
      status.value = 'closed'
      return
    }
    if (!http || typeof http.post !== 'function') {
      status.value = 'failed'
      return
    }
    // Fetch once after the first open as well: a terminal event can land
    // between the initial detail GET and the subscribed SSE connection.
    needsCatchupOnOpen = true
    const serial = ++generation
    const abort = new AbortController()
    controller = abort
    const isCurrent = () =>
      serial === generation &&
      canonicalUuid(jobId.value) === id &&
      active.value &&
      !isDocumentHidden() &&
      !abort.signal.aborted

    const localStreamId = `jobs/${id}/telemetry`
    const fullStreamId = `plugin/${pluginId}/${localStreamId}`

    const stream = new PluginStreamClient(pluginId, fullStreamId, {
      transport: 'sse',
      fetchTicket: async (): Promise<StreamTicket> => {
        const raw = await http.post<unknown>(
          trainingEndpoints.jobs.telemetryStreamTicket(id),
          {},
          { signal: abort.signal, timeout: 15000, suppressErrorToast: true },
        )
        const ticket = unwrapTrainingApiPayload(raw)
        if (!isCurrent()) throw new Error('Inactive telemetry stream')
        if (
          !isRecord(ticket) ||
          typeof ticket.stream_id !== 'string' ||
          ticket.stream_id.toLowerCase() !== localStreamId ||
          typeof ticket.url !== 'string' ||
          !/^(?:https?:\/\/|\/)/.test(ticket.url) ||
          hasUnsafeUrlCharacters(ticket.url) ||
          typeof ticket.expires_at !== 'number' ||
          !Number.isFinite(ticket.expires_at) ||
          ticket.expires_at <= Date.now() / 1000
        ) {
          throw new Error('Invalid telemetry stream ticket')
        }
        const url = new URL(ticket.url, window.location.origin)
        if (
          url.origin !== window.location.origin ||
          !['http:', 'https:'].includes(url.protocol) ||
          url.username ||
          url.password ||
          url.hash
        ) {
          throw new Error('Invalid telemetry stream origin')
        }
        return { url: url.href, expires_at: ticket.expires_at }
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
        } else if (nextStatus === 'open' && needsCatchupOnOpen) {
          needsCatchupOnOpen = false
          flushCatchup()
        }
        status.value = nextStatus
      },
    })

    client = stream
    stream.onEvent(event => {
      if (
        !isCurrent() ||
        event.stream_id !== fullStreamId ||
        event.event_type !== 'training.telemetry.updated' ||
        !isRecord(event.data) ||
        typeof event.data.job_id !== 'string' ||
        !sameUuid(event.data.job_id, id) ||
        typeof event.data.kind !== 'string' ||
        !kindSet.has(event.data.kind)
      ) {
        return
      }
      dispatchThrottled(event.data.kind as JobTelemetryKind)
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
    } else if (active.value && jobId.value) {
      needsCatchupOnOpen = true
      void connect()
    }
  }

  watch(
    [jobId, active],
    ([id, isActive], prev) => {
      if (prev && canonicalUuid(prev[0] || '') !== canonicalUuid(id || '')) {
        needsCatchupOnOpen = false
      }
      if (isActive && id && !isDocumentHidden()) void connect()
      else closeStream()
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
    close: closeStream,
    reconnect: connect,
  }
}
