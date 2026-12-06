import { inject } from 'vue'

export type TrainingI18nParams = Record<string, string | number>

export interface TrainingPluginSdkI18n {
  i18n?: (key: string, params?: TrainingI18nParams) => string
}

export interface TrainingI18n {
  t: (
    key: string,
    fallbackOrParams?: string | TrainingI18nParams,
    params?: TrainingI18nParams,
  ) => string
}

export function useTrainingI18n(): TrainingI18n {
  const pluginSDK = inject<TrainingPluginSdkI18n | null>('pluginSDK', null)

  function t(
    key: string,
    fallbackOrParams: string | TrainingI18nParams = key,
    explicitParams?: TrainingI18nParams,
  ): string {
    const fallback = typeof fallbackOrParams === 'string' ? fallbackOrParams : key
    const params = typeof fallbackOrParams === 'string' ? explicitParams : fallbackOrParams
    try {
      const translated = pluginSDK?.i18n?.(key, params)
      if (translated && translated !== key) return translated
    } catch {
      // 独立预览环境可能没有宿主 i18n，保留本地 fallback。
    }
    return interpolate(fallback, params)
  }

  return { t }
}

function interpolate(template: string, params?: TrainingI18nParams): string {
  if (!params) return template
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, key) => (
    Object.prototype.hasOwnProperty.call(params, key) ? String(params[key]) : match
  ))
}
