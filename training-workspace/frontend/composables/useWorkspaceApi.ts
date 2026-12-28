import { inject, ref } from 'vue'
import { useWorkspacePresentation } from './useWorkspacePresentation.ts'
import { useWorkspaceI18n } from './useWorkspaceI18n.ts'

export interface WorkspaceHttpClient {
  get<T = unknown>(url: string, config?: Record<string, unknown>): Promise<T>
  post<T = unknown>(url: string, data?: unknown, config?: Record<string, unknown>): Promise<T>
  put<T = unknown>(url: string, data?: unknown, config?: Record<string, unknown>): Promise<T>
  delete<T = unknown>(url: string, config?: Record<string, unknown>): Promise<T>
}

interface PluginFrontendHost {
  notify?: (message: string, type: 'success' | 'error' | 'warning' | 'info') => void
  hasPermission?: (permission: string | string[]) => boolean
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function unwrap<T>(value: unknown): T {
  if (isRecord(value) && value.status === 1 && Object.prototype.hasOwnProperty.call(value, 'data')) {
    return value.data as T
  }
  return value as T
}

export function workspaceErrorMessage(error: unknown, fallback = ''): string {
  if (isRecord(error) && isRecord(error.response) && isRecord(error.response.data)) {
    const responseData = error.response.data
    const message = safeErrorText(responseData.message)
    if (message) return message
    const detail = safeErrorText(responseData.detail)
    if (detail) return detail
    const errorText = safeErrorText(responseData.error)
    if (errorText) return errorText
  }
  if (error instanceof Error) {
    const message = safeErrorText(error.message)
    if (message) return message
  }
  if (isRecord(error)) {
    const message = safeErrorText(error.message)
    if (message) return message
  }
  return fallback
}

export function workspaceErrorCode(error: unknown): string | null {
  if (!isRecord(error) || !isRecord(error.response) || !isRecord(error.response.data)) return null
  return typeof error.response.data.code === 'string' ? error.response.data.code : null
}

export function workspaceErrorStatus(error: unknown): number | null {
  if (!isRecord(error) || !isRecord(error.response)) return null
  const rawStatus = error.response.status
  if (typeof rawStatus === 'number' && Number.isInteger(rawStatus)) return rawStatus
  if (typeof rawStatus === 'string' && /^\d{3}$/.test(rawStatus)) return Number(rawStatus)
  return null
}

export interface WorkspaceStorageQuotaError {
  code: 'training_workspace.storage_quota_exceeded' | 'training_workspace.storage_quota_unavailable' | 'training_workspace.storage_quota_unconfigured'
  scope?: 'user' | 'project'
  requestedBytes?: number
  remainingBytes?: number
}

export function workspaceStorageQuotaError(error: unknown): WorkspaceStorageQuotaError | null {
  if (workspaceErrorStatus(error) !== 409 || !isRecord(error) || !isRecord(error.response) || !isRecord(error.response.data)) return null
  const data = error.response.data
  const code = data.code
  if (code !== 'training_workspace.storage_quota_exceeded' && code !== 'training_workspace.storage_quota_unavailable' && code !== 'training_workspace.storage_quota_unconfigured') return null
  const quota: WorkspaceStorageQuotaError = { code }
  if (isRecord(data.details)) {
    const scope = data.details.scope
    const trustedScope = scope === 'user' || scope === 'project'
    const requested = data.details.requested_bytes
    if ((scope === undefined || trustedScope) && typeof requested === 'number' && Number.isSafeInteger(requested) && requested > 0) {
      quota.requestedBytes = requested
    }
    if (trustedScope) {
      quota.scope = scope
      const remaining = data.details.remaining_bytes
      if (typeof remaining === 'number' && Number.isSafeInteger(remaining) && remaining >= 0) quota.remainingBytes = remaining
    }
  }
  return quota
}

const runtimeFailureCodes = ['runtime_pool_capacity_unavailable', 'runtime_pool_missing',
  'runtime_pool_down', 'runtime_pool_draining', 'runtime_pool_placement_unavailable'] as const
const runtimeDimensions = ['cpu', 'memory', 'disk', 'running_slots', 'starting_slots'] as const
type RuntimeFailureCode = typeof runtimeFailureCodes[number]
type RuntimeDimension = typeof runtimeDimensions[number]
type RuntimeAmount = 'cpu_millicores' | 'memory_bytes' | 'disk_bytes' | 'running_slots' | 'starting_slots'

export interface WorkspaceRuntimeStartFailure {
  code: RuntimeFailureCode
  dimensions: RuntimeDimension[]
  requested: Partial<Record<RuntimeAmount, number>>
  available: Partial<Record<RuntimeAmount, number>>
}

function safeRuntimeAmounts(value: unknown, keys: RuntimeAmount[]): Partial<Record<RuntimeAmount, number>> {
  const result: Partial<Record<RuntimeAmount, number>> = {}
  if (!isRecord(value)) return result
  for (const key of keys) {
    const amount = value[key]
    if (typeof amount === 'number' && Number.isSafeInteger(amount) && amount >= 0) result[key] = amount
  }
  return result
}

/** Interpret only the bounded, owner-scoped error contract; never render server messages or addresses. */
export function workspaceRuntimeStartFailure(value: unknown): WorkspaceRuntimeStartFailure | null {
  if (!isRecord(value) || typeof value.code !== 'string') return null
  const code = value.code
  if (!runtimeFailureCodes.some(item => item === code)) return null
  const result: WorkspaceRuntimeStartFailure = { code: code as RuntimeFailureCode, dimensions: [], requested: {}, available: {} }
  if (code !== 'runtime_pool_capacity_unavailable' || !isRecord(value.details)) return result
  const details = value.details
  const dimensions = details.dimensions
  if (Array.isArray(dimensions)) result.dimensions = runtimeDimensions.filter(dimension => dimensions.includes(dimension))
  result.requested = safeRuntimeAmounts(details.requested, ['cpu_millicores', 'memory_bytes', 'disk_bytes'])
  if (details.scope === 'pool' || details.scope === 'eligible_hosts') {
    result.available = safeRuntimeAmounts(details.available, ['cpu_millicores', 'memory_bytes', 'disk_bytes', 'running_slots', 'starting_slots'])
  }
  return result
}

export function workspaceRuntimeStartError(error: unknown): WorkspaceRuntimeStartFailure | null {
  if (workspaceErrorStatus(error) !== 409 || !isRecord(error) || !isRecord(error.response) || !isRecord(error.response.data)) return null
  const data = error.response.data
  if (typeof data.code !== 'string' || !data.code.startsWith('training_workspace.')) return null
  return workspaceRuntimeStartFailure({ code: data.code.slice('training_workspace.'.length), details: data.details })
}

function safeErrorText(value: unknown): string {
  if (typeof value !== 'string') return ''
  const normalized = value.trim()
  return /^(?:request failed with status code \d+|network error|failed to fetch)$/i.test(normalized)
    ? ''
    : normalized
}

export function useWorkspaceApi() {
  useWorkspacePresentation()
  const { t } = useWorkspaceI18n()
  const client = inject<WorkspaceHttpClient | null>('httpClient', null)
  const host = inject<PluginFrontendHost | null>('pluginFrontendHost', null)
  const loading = ref(0)

  function notify(message: string, type: 'success' | 'error' | 'warning' | 'info' = 'info') {
    host?.notify?.(message, type)
  }

  async function apiCall<T>(call: (http: WorkspaceHttpClient) => Promise<unknown>, silent = false): Promise<T> {
    if (!client) throw new Error('HTTP 客户端未初始化')
    loading.value += 1
    try {
      return unwrap<T>(await call(client))
    } catch (error) {
      if (!silent) {
        notify(workspaceErrorMessage(
          error,
          t('training_workspace.common.errors.requestFailed', '操作失败，请稍后重试'),
        ), 'error')
      }
      throw error
    } finally {
      loading.value = Math.max(0, loading.value - 1)
    }
  }

  return {
    apiCall,
    loading,
    notify,
    hasPermission: (permission: string | string[]) => Boolean(host?.hasPermission?.(permission)),
  }
}
