import { inject, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'
import { PluginStreamClient, type PluginStreamClientStatus, type StreamTicket } from '@tenon/plugin-sdk'
import type { AdminWorkspaceTelemetrySnapshot, WorkspaceTelemetryItem } from '../types/workspaceSession.ts'
import { workspaceEndpoints } from './workspaceEndpoints.ts'
import { workspaceErrorStatus } from './useWorkspaceApi.ts'

interface HttpClientLike {
  get<T>(url: string, config?: Record<string, unknown>): Promise<T>
  post<T>(url: string, data?: unknown, config?: Record<string, unknown>): Promise<T>
}

const MIN_REFRESH_INTERVAL_MS = 2_000
const ACTIVE_FALLBACK_MS = 15_000
const IDLE_FALLBACK_MS = 30_000
const LOCAL_STREAM_ID = 'admin/workspaces/telemetry'

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function unwrapPayload(raw: unknown): unknown {
  if (isRecord(raw) && 'data' in raw && 'status' in raw) return raw.data
  return raw
}

function optionalNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
}

function nonNegativeInt(value: unknown): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0
}

function parseTelemetryItem(raw: unknown): WorkspaceTelemetryItem | null {
  if (!isRecord(raw) || typeof raw.workspace_id !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(raw.workspace_id)) return null
  return {
    workspace_id: raw.workspace_id,
    state: typeof raw.state === 'string' ? raw.state : 'unknown',
    cpu_percent: optionalNumber(raw.cpu_percent),
    cpu_limit_millicores: optionalNumber(raw.cpu_limit_millicores),
    memory_used_bytes: optionalNumber(raw.memory_used_bytes),
    memory_limit_bytes: optionalNumber(raw.memory_limit_bytes),
    memory_percent: optionalNumber(raw.memory_percent),
    storage_used_bytes: nonNegativeInt(raw.storage_used_bytes),
    storage_quota_bytes: nonNegativeInt(raw.storage_quota_bytes),
    storage_percent: optionalNumber(raw.storage_percent),
    storage_status: typeof raw.storage_status === 'string' ? raw.storage_status : 'unknown',
    network_ingress_bytes: Number.isSafeInteger(raw.network_ingress_bytes) ? optionalNumber(raw.network_ingress_bytes) : null,
    network_egress_bytes: Number.isSafeInteger(raw.network_egress_bytes) ? optionalNumber(raw.network_egress_bytes) : null,
    network_peak_connections: Number.isSafeInteger(raw.network_peak_connections) ? optionalNumber(raw.network_peak_connections) : null,
    gpu_percent: optionalNumber(raw.gpu_percent),
    gpu_memory_used_bytes: optionalNumber(raw.gpu_memory_used_bytes),
    gpu_memory_total_bytes: optionalNumber(raw.gpu_memory_total_bytes),
    gpu_count: optionalNumber(raw.gpu_count),
    sampled_at: typeof raw.sampled_at === 'string' ? raw.sampled_at : null,
  }
}

function parseSnapshot(raw: unknown): AdminWorkspaceTelemetrySnapshot {
  const payload = unwrapPayload(raw)
  if (!isRecord(payload) || !Array.isArray(payload.items)) {
    return { sampled_at: null, items: [] }
  }
  const items: WorkspaceTelemetryItem[] = []
  for (const item of payload.items) {
    const parsed = parseTelemetryItem(item)
    if (parsed) items.push(parsed)
  }
  return {
    sampled_at: typeof payload.sampled_at === 'string' ? payload.sampled_at : null,
    items,
  }
}

function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.hidden === true
}

function hasUnsafeUrlChars(value: string): boolean {
  return /[\u0000-\u001F\u007F\s]/.test(value)
}

/**
 * 订阅管理员工作区实时遥测 SSE 流（`admin/workspaces/telemetry`）。
 * 仅在卡片视图激活且页面可见时建立 SSE 连接；收到 `workspace.telemetry.updated`
 * 事件或重连时节流刷新快照，切回列表视图或离开页面时自动释放连接。
 */
export function useWorkspaceTelemetryStream(
  active: Readonly<Ref<boolean>>,
  onLifecycleEvent?: () => void,
) {
  const http = inject<HttpClientLike | null>('httpClient', null)
  const sdk = inject<{ pluginId?: string | null } | null>('pluginSDK', null)

  const status = ref<PluginStreamClientStatus>('idle')
  const telemetryMap = ref<Record<string, WorkspaceTelemetryItem>>({})
  const lastUpdatedAt = ref<string | null>(null)

  let generation = 0
  let controller: AbortController | null = null
  let client: PluginStreamClient | null = null
  let throttleTimer: ReturnType<typeof setTimeout> | null = null
  let fallbackTimer: ReturnType<typeof setTimeout> | null = null
  let lastFetchAt = -Infinity
  let fetchGeneration: number | null = null
  let pendingFetch = false
  let pendingCatalogRefresh = false

  function clearTimers(): void {
    if (throttleTimer !== null) clearTimeout(throttleTimer)
    if (fallbackTimer !== null) clearTimeout(fallbackTimer)
    throttleTimer = fallbackTimer = null
    pendingFetch = pendingCatalogRefresh = false
  }

  function closeStream(): void {
    generation += 1
    clearTimers()
    controller?.abort()
    controller = null
    client?.close()
    client = null
    telemetryMap.value = {}
    lastUpdatedAt.value = null
    lastFetchAt = -Infinity
    status.value = 'closed'
  }

  function scheduleFallback(serial: number): void {
    if (fallbackTimer !== null) clearTimeout(fallbackTimer)
    if (serial !== generation || !active.value || isDocumentHidden()) return
    const hasLive = Object.values(telemetryMap.value).some(item =>
      ['running', 'idle', 'starting', 'stopping', 'creating', 'recovering'].includes(item.state),
    )
    fallbackTimer = setTimeout(() => {
      fallbackTimer = null
      if (serial !== generation || !active.value || isDocumentHidden()) return
      void fetchSnapshot(false, true)
    }, hasLive ? ACTIVE_FALLBACK_MS : IDLE_FALLBACK_MS)
  }

  async function fetchSnapshot(force = false, refreshCatalog = false): Promise<void> {
    if (!http || typeof http.get !== 'function' || !active.value || isDocumentHidden()) return
    const serial = generation
    if (refreshCatalog) pendingCatalogRefresh = true
    if (fetchGeneration === serial) {
      pendingFetch = true
      return
    }
    const elapsed = Date.now() - lastFetchAt
    if (!force && elapsed < MIN_REFRESH_INTERVAL_MS) {
      pendingFetch = true
      if (throttleTimer === null) {
        throttleTimer = setTimeout(() => {
          throttleTimer = null
          if (serial === generation && pendingFetch && active.value && !isDocumentHidden()) {
            pendingFetch = false
            void fetchSnapshot(true)
          }
        }, Math.max(0, MIN_REFRESH_INTERVAL_MS - elapsed))
      }
      return
    }
    fetchGeneration = serial
    pendingFetch = false
    lastFetchAt = Date.now()
    const shouldRefreshCatalog = pendingCatalogRefresh
    pendingCatalogRefresh = false
    try {
      const raw = await http.get<unknown>(workspaceEndpoints.adminWorkspaceTelemetry(), {
        signal: controller?.signal,
        timeout: 15_000,
        suppressErrorToast: true,
      })
      if (serial !== generation) return
      const snapshot = parseSnapshot(raw)
      const next: Record<string, WorkspaceTelemetryItem> = Object.create(null)
      for (const item of snapshot.items) next[item.workspace_id] = item
      telemetryMap.value = next
      lastUpdatedAt.value = snapshot.sampled_at
      if (shouldRefreshCatalog) onLifecycleEvent?.()
    } catch (error) {
      if (serial !== generation) return
      // Failed authorization or a stale snapshot must not leave old resource values visible.
      telemetryMap.value = {}
      lastUpdatedAt.value = null
      const code = workspaceErrorStatus(error)
      if (code === 401 || code === 403) {
        onLifecycleEvent?.()
        closeStream()
      }
    } finally {
      if (fetchGeneration === serial) fetchGeneration = null
      if (serial === generation && active.value && !isDocumentHidden()) {
        scheduleFallback(serial)
        if (pendingFetch) void fetchSnapshot(false)
      }
    }
  }

  async function connect(): Promise<void> {
    const pluginId = sdk?.pluginId || 'training-workspace'
    closeStream()
    if (!active.value || isDocumentHidden()) return
    const serial = ++generation
    const abort = new AbortController()
    controller = abort
    const isCurrent = () =>
      serial === generation && active.value && !isDocumentHidden() && !abort.signal.aborted

    // The authenticated REST snapshot is the projection, including for scoped admins.
    void fetchSnapshot(true)
    if (!http || typeof http.post !== 'function') {
      status.value = 'failed'
      return
    }

    const fullStreamId = `plugin/${pluginId}/${LOCAL_STREAM_ID}`
    let hasOpenedOnce = false
    const stream = new PluginStreamClient(pluginId, fullStreamId, {
      transport: 'sse',
      fetchTicket: async (): Promise<StreamTicket> => {
        let raw: unknown
        try {
          raw = await http.post<unknown>(
            workspaceEndpoints.adminWorkspaceTelemetryStreamTicket(),
            {},
            { signal: abort.signal, timeout: 15_000, suppressErrorToast: true },
          )
        } catch (error) {
          if (isCurrent() && [401, 403].includes(workspaceErrorStatus(error) ?? 0)) {
            // Scoped managers may read their own snapshots but cannot subscribe
            // to the global stream. Stop SDK retries; visible fallback remains.
            stream.close()
          }
          throw error
        }
        const ticket = unwrapPayload(raw)
        if (!isCurrent()) throw new Error('Inactive telemetry stream')
        if (
          !isRecord(ticket) ||
          ticket.stream_id !== LOCAL_STREAM_ID ||
          typeof ticket.url !== 'string' ||
          !/^(?:https?:\/\/|\/)/.test(ticket.url) ||
          hasUnsafeUrlChars(ticket.url) ||
          typeof ticket.expires_at !== 'number' ||
          !Number.isFinite(ticket.expires_at) ||
          ticket.expires_at <= Date.now() / 1000
        ) throw new Error('Invalid workspace telemetry stream ticket')
        const resolvedUrl = new URL(ticket.url, window.location.origin)
        if (
          resolvedUrl.origin !== window.location.origin ||
          resolvedUrl.pathname !== `/api/plugins/${pluginId}/streams/${LOCAL_STREAM_ID}/sse` ||
          !resolvedUrl.searchParams.get('ws_ticket') ||
          [...resolvedUrl.searchParams.keys()].some(key => key !== 'ws_ticket') ||
          !['http:', 'https:'].includes(resolvedUrl.protocol) ||
          resolvedUrl.username || resolvedUrl.password || resolvedUrl.hash
        ) throw new Error('Invalid workspace telemetry stream scope')
        return { url: resolvedUrl.href, expires_at: ticket.expires_at }
      },
      onStatus: (nextStatus) => {
        if (!isCurrent()) return
        status.value = nextStatus
        // 首次打开时 connect() 顶部已主动拉取过最新快照，无需 2 秒后再重复全量刷新目录；
        // 仅在断线重连后重新 open 时补拉一次快照与目录。
        if (nextStatus === 'open') {
          if (hasOpenedOnce) void fetchSnapshot(false, true)
          hasOpenedOnce = true
        }
      },
    })

    client = stream
    stream.onEvent((event) => {
      if (!isCurrent() || event.stream_id !== fullStreamId ||
          event.event_type !== 'workspace.telemetry.updated' ||
          !isRecord(event.data) || Object.keys(event.data).length !== 0) return
      void fetchSnapshot(false, true)
    })
    status.value = 'connecting'
    try {
      await stream.connect()
    } catch {
      if (isCurrent()) status.value = 'failed'
    }
  }

  function handleVisibilityChange(): void {
    if (!active.value) return
    if (isDocumentHidden()) {
      closeStream()
    } else {
      void connect()
    }
  }

  watch(
    active,
    (isActive) => {
      if (isActive) {
        void connect()
      } else {
        closeStream()
      }
    },
    { immediate: true },
  )

  onMounted(() => {
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityChange)
    }
  })

  onBeforeUnmount(() => {
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
    closeStream()
  })

  return {
    status,
    telemetryMap,
    lastUpdatedAt,
    refreshTelemetry: () => fetchSnapshot(true),
  }
}
