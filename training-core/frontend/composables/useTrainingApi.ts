/**
 * useTrainingApi — 封装训练插件 API 调用，错误提示走宿主 pluginFrontendHost.notify。
 *
 * 用法：
 *   const { httpClient, apiCall, showSuccess, showError } = useTrainingApi()
 *   const data = await apiCall(c => c.get(trainingEndpoints.projects.list()))
 *   showSuccess('项目已创建')
 */
import { ref, inject } from 'vue'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useTrainingPresentation } from './useTrainingPresentation.ts'

export type TrainingNotifyType = 'success' | 'error' | 'warning' | 'info'
export type TrainingPermissionInput = string | string[]

export type TrainingRequestConfig = Record<string, unknown>

export interface TrainingHttpClient {
  get<TResponse = unknown>(url: string, config?: TrainingRequestConfig): Promise<TResponse>
  post<TResponse = unknown>(
    url: string,
    data?: unknown,
    config?: TrainingRequestConfig,
  ): Promise<TResponse>
  put<TResponse = unknown>(
    url: string,
    data?: unknown,
    config?: TrainingRequestConfig,
  ): Promise<TResponse>
  putPresigned(url: string, body: Blob, options: { objectKey: string; signal?: AbortSignal }): Promise<void>
  delete<TResponse = unknown>(url: string, config?: TrainingRequestConfig): Promise<TResponse>
}

export interface PluginFrontendHost {
  notify?: (message: string, type: TrainingNotifyType) => void
  confirm?: (
    title: string,
    description: string,
    level?: 'warning' | 'error' | 'info' | 'success' | 'primary',
  ) => Promise<boolean>
  confirmPendingApproval?: (id: string, onFailure?: (reason: string) => void) => Promise<'succeeded' | 'pending' | 'cancelled' | 'failed' | 'unavailable'>
  hasPermission?: (permission: TrainingPermissionInput) => boolean
}

interface SuccessEnvelope<TData = unknown> {
  status: 1
  data: TData
  message?: unknown
}

interface ApiCallOptions {
  silent?: boolean
}

export function useTrainingApi() {
  useTrainingPresentation()
  const httpClient = inject<TrainingHttpClient | null>('httpClient', null)
  const pluginFrontendHost = inject<PluginFrontendHost | null>('pluginFrontendHost', null)
  const loading = ref(0)
  const { t } = useTrainingI18n()

  function notify(msg: string, type: TrainingNotifyType = 'info') {
    if (typeof pluginFrontendHost?.notify === 'function') {
      pluginFrontendHost.notify(msg, type)
    } else {
      // eslint-disable-next-line no-console
      console.warn(`[training-core][${type}] ${msg}`)
    }
  }

  function hasPermission(permission: TrainingPermissionInput): boolean {
    return typeof pluginFrontendHost?.hasPermission === 'function'
      ? Boolean(pluginFrontendHost.hasPermission(permission))
      : false
  }

  async function confirm(
    title: string,
    description: string,
    level: 'warning' | 'error' | 'info' | 'success' | 'primary' = 'warning',
  ): Promise<boolean> {
    if (typeof pluginFrontendHost?.confirm !== 'function') return false
    try {
      return Boolean(await pluginFrontendHost.confirm(title, description, level))
    } catch {
      return false
    }
  }

  function withSilentErrorSuppression(client: TrainingHttpClient): TrainingHttpClient {
    const suppress = (config?: TrainingRequestConfig): TrainingRequestConfig => ({
      ...(config ?? {}),
      suppressErrorToast: true,
    })
    return {
      get: (url, config) => client.get(url, suppress(config)),
      post: (url, data, config) => client.post(url, data, suppress(config)),
      put: (url, data, config) => client.put(url, data, suppress(config)),
      putPresigned: (url, body, options) => client.putPresigned(url, body, options),
      delete: (url, config) => client.delete(url, suppress(config)),
    }
  }

  async function apiCall<T = unknown>(
    fn: (client: TrainingHttpClient) => Promise<T>,
    options: ApiCallOptions = {},
  ): Promise<T | null> {
    if (!httpClient) {
      if (!options.silent) {
        notify(t('training_core.common.errors.httpClientMissing', 'HTTP 客户端未初始化'), 'error')
      }
      return null
    }
    loading.value += 1
    try {
      const client = options.silent ? withSilentErrorSuppression(httpClient) : httpClient
      return unwrapTrainingApiPayload(await fn(client)) as T
    } catch (err: unknown) {
      if (!options.silent) {
        notify(
          trainingApiErrorMessage(
            err,
            t('training_core.common.errors.unknown', '未知错误'),
          ),
          'error',
        )
      }
      throw err
    } finally {
      loading.value = Math.max(0, loading.value - 1)
    }
  }

  return {
    httpClient,
    apiCall,
    loading,
    notify,
    confirm,
    confirmPendingApproval: pluginFrontendHost?.confirmPendingApproval,
    hasPermission,
    showSuccess: (msg: string) => notify(msg, 'success'),
    showError: (msg: string) => notify(msg, 'error'),
    showWarning: (msg: string) => notify(msg, 'warning'),
    showInfo: (msg: string) => notify(msg, 'info'),
  }
}

export function unwrapTrainingApiPayload<TData = unknown>(result: unknown): TData | unknown {
  if (isSuccessEnvelope(result)) return result.data
  return result
}

export function trainingApiErrorStatus(err: unknown): number | null {
  if (!isRecord(err) || !isRecord(err.response)) return null
  const rawStatus = err.response.status
  if (typeof rawStatus === 'number' && Number.isInteger(rawStatus)) return rawStatus
  if (typeof rawStatus === 'string' && /^\d{3}$/.test(rawStatus)) return Number(rawStatus)
  return null
}

export function trainingApiErrorCode(err: unknown): string | null {
  const data = extractResponseData(err)
  return isRecord(data) && typeof data.code === 'string' ? data.code : null
}

function isSuccessEnvelope<TData = unknown>(value: unknown): value is SuccessEnvelope<TData> {
  return (
    isRecord(value) &&
    value.status === 1 &&
    Object.prototype.hasOwnProperty.call(value, 'data')
  )
}

export function trainingApiErrorMessage(err: unknown, unknownMessage: string): string {
  if (!err) return unknownMessage
  const respData = extractResponseData(err)
  if (respData) {
    if (typeof respData === 'string') return safeErrorText(respData) || unknownMessage
    if (isRecord(respData)) {
      if (isRecord(respData.message) && respData.message.key === 'api.plugin.operationFailed') return unknownMessage
      const message = safeErrorText(fieldAsText(respData, 'message'))
      if (message) return message
      const detail = safeErrorText(fieldAsText(respData, 'detail'))
      if (detail) return detail
      const error = safeErrorText(fieldAsText(respData, 'error'))
      if (error) return error
    }
  }
  if (err instanceof Error && err.message) return safeErrorText(err.message) || unknownMessage
  if (isRecord(err)) {
    const message = safeErrorText(fieldAsText(err, 'message'))
    if (message) return message
  }
  return unknownMessage
}

function safeErrorText(value: string): string {
  const normalized = value.trim()
  if (!normalized || /^(?:request failed with status code \d+|network error|failed to fetch|\[object Object\]|HTTP \d{3}:[\s\S]*)$/i.test(normalized)) {
    return ''
  }
  return normalized
}

function extractResponseData(err: unknown): unknown {
  if (!isRecord(err) || !isRecord(err.response)) return null
  return err.response.data
}

function fieldAsText(source: Record<string, unknown>, key: string): string {
  const value = source[key]
  if (typeof value === 'string') return value
  if (isRecord(value) && typeof value.fallback === 'string') return value.fallback
  return ''
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}
