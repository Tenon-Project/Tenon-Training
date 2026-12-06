import { inject, ref } from 'vue'
import { useCvatPresentation } from './useCvatPresentation.ts'
import { useCvatI18n } from './useCvatI18n.ts'

export interface CvatHttpClient {
  get<T = unknown>(url: string, config?: Record<string, unknown>): Promise<T>
  post<T = unknown>(url: string, data?: unknown, config?: Record<string, unknown>): Promise<T>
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

function errorMessage(error: unknown, fallback: string): string {
  if (isRecord(error) && isRecord(error.response) && isRecord(error.response.data)) {
    const message = error.response.data.message
    if (typeof message === 'string' && message.trim() && !/^Request failed with status code \d+$/i.test(message.trim())) {
      return message
    }
  }
  return fallback
}

export function useCvatApi() {
  useCvatPresentation()
  const { t } = useCvatI18n()
  const client = inject<CvatHttpClient | null>('httpClient', null)
  const host = inject<PluginFrontendHost | null>('pluginFrontendHost', null)
  const loading = ref(0)

  function notify(message: string, type: 'success' | 'error' | 'warning' | 'info' = 'info') {
    host?.notify?.(message, type)
  }

  async function apiCall<T>(call: (http: CvatHttpClient) => Promise<unknown>, silent = false): Promise<T | null> {
    if (!client) {
      if (!silent) notify(t('training_cvat.errors.httpClientUnavailable', 'HTTP 客户端未初始化'), 'error')
      return null
    }
    loading.value += 1
    try {
      return unwrap<T>(await call(client))
    } catch (error) {
      if (!silent) notify(errorMessage(error, t('training_cvat.errors.requestFailed', '操作失败，请稍后重试')), 'error')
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
