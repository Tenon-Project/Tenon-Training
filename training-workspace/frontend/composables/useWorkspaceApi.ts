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

export function workspaceErrorStatus(error: unknown): number | null {
  if (!isRecord(error) || !isRecord(error.response)) return null
  const rawStatus = error.response.status
  if (typeof rawStatus === 'number' && Number.isInteger(rawStatus)) return rawStatus
  if (typeof rawStatus === 'string' && /^\d{3}$/.test(rawStatus)) return Number(rawStatus)
  return null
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
