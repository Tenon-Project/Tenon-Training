import { inject, ref } from 'vue'
import { useSchedulerI18n } from './useSchedulerI18n.ts'

export type SchedulerNotifyType = 'success' | 'error' | 'warning' | 'info'
export type SchedulerPermissionInput = string | string[]
export type SchedulerRequestConfig = Record<string, unknown>

export interface SchedulerHttpClient {
  get<TResponse = unknown>(url: string, config?: SchedulerRequestConfig): Promise<TResponse>
  post<TResponse = unknown>(url: string, data?: unknown, config?: SchedulerRequestConfig): Promise<TResponse>
}

interface SchedulerFrontendHost {
  notify?: (message: string, type: SchedulerNotifyType) => void
  confirm?: (title: string, description: string, level?: 'warning' | 'error') => Promise<boolean>
  hasPermission?: (permission: SchedulerPermissionInput) => boolean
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

function errorMessage(error: unknown, fallback: string): string {
  if (isRecord(error) && isRecord(error.response) && isRecord(error.response.data)) {
    const responseData = error.response.data
    const message = safeErrorText(responseData.message)
    if (message) return message
    const detail = safeErrorText(responseData.detail)
    if (detail) return detail
    const responseError = safeErrorText(responseData.error)
    if (responseError) return responseError
  }
  if (error instanceof Error) {
    const message = safeErrorText(error.message)
    if (message) return message
  }
  return fallback
}

function safeErrorText(value: unknown): string {
  if (typeof value !== 'string') return ''
  const normalized = value.trim()
  return /^(?:request failed with status code \d+|network error|failed to fetch)$/i.test(normalized)
    ? ''
    : normalized
}

export function useSchedulerApi() {
  const client = inject<SchedulerHttpClient | null>('httpClient', null)
  const host = inject<SchedulerFrontendHost | null>('pluginFrontendHost', null)
  const { t } = useSchedulerI18n()
  const loading = ref(0)

  function notify(message: string, type: SchedulerNotifyType = 'info'): void {
    host?.notify?.(message, type)
  }

  async function confirm(title: string, description: string, level: 'warning' | 'error' = 'warning'): Promise<boolean> {
    if (!host?.confirm) return false
    try {
      return Boolean(await host.confirm(title, description, level))
    } catch {
      return false
    }
  }

  async function apiCall<T>(call: (http: SchedulerHttpClient) => Promise<unknown>, silent = false): Promise<T | null> {
    if (!client) {
      if (!silent) notify(t('training_scheduler.errors.httpClientUnavailable', 'HTTP 客户端未初始化'), 'error')
      return null
    }
    loading.value += 1
    try {
      return unwrap<T>(await call(client))
    } catch (error) {
      if (!silent) notify(errorMessage(error, t('training_scheduler.errors.requestFailed', '操作失败，请稍后重试')), 'error')
      throw error
    } finally {
      loading.value = Math.max(0, loading.value - 1)
    }
  }

  return {
    apiCall,
    loading,
    confirm,
    notify,
    hasPermission: (permission: SchedulerPermissionInput): boolean => Boolean(host?.hasPermission?.(permission)),
  }
}
