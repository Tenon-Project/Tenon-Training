import { inject } from 'vue'

export type SchedulerI18nParams = Record<string, string | number>

interface SchedulerPluginSdkI18n {
  i18n?: (key: string, params?: SchedulerI18nParams) => string
}

export interface SchedulerI18n {
  t: (key: string, fallback: string, params?: SchedulerI18nParams) => string
}

/** Scheduler plugin 的本地化入口；宿主未注入 i18n 的预览环境保留已登记的 fallback。 */
export function useSchedulerI18n(): SchedulerI18n {
  const pluginSDK = inject<SchedulerPluginSdkI18n | null>('pluginSDK', null)

  function t(key: string, fallback: string, params?: SchedulerI18nParams): string {
    try {
      const translated = pluginSDK?.i18n?.(key, params)
      if (translated && translated !== key) return translated
    } catch {
      // 独立预览和单测环境不一定装配宿主 i18n。
    }
    if (!params) return fallback
    return fallback.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name) => (
      Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match
    ))
  }

  return { t }
}
