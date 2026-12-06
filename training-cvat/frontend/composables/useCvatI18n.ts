import { inject } from 'vue'

export type CvatI18nParams = Record<string, string | number>

interface CvatPluginSdkI18n {
  i18n?: (key: string, params?: CvatI18nParams) => string
}

export interface CvatI18n {
  t: (key: string, fallback: string, params?: CvatI18nParams) => string
}

/** 动态 CVAT 插件的本地化入口；独立预览没有宿主 i18n 时使用已登记的 fallback。 */
export function useCvatI18n(): CvatI18n {
  const pluginSDK = inject<CvatPluginSdkI18n | null>('pluginSDK', null)

  function t(key: string, fallback: string, params?: CvatI18nParams): string {
    try {
      const translated = pluginSDK?.i18n?.(key, params)
      if (translated && translated !== key) return translated
    } catch {
      // 预览和单测环境不一定注入宿主 i18n。
    }
    return interpolate(fallback, params)
  }

  return { t }
}

function interpolate(template: string, params?: CvatI18nParams): string {
  if (!params) return template
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, key) => (
    Object.prototype.hasOwnProperty.call(params, key) ? String(params[key]) : match
  ))
}
