import { inject } from 'vue'

export type WorkspaceI18nParams = Record<string, string | number>

interface WorkspacePluginSdkI18n {
  i18n?: (key: string, params?: WorkspaceI18nParams) => string
}

export interface WorkspaceI18n {
  t: (key: string, fallback?: string, params?: WorkspaceI18nParams) => string
}

/**
 * 工作区动态插件的本地化入口。
 *
 * 宿主运行时提供 pluginSDK.i18n；独立预览与 Vitest 中则回退到调用方给出的
 * 已登记文案，避免页面在没有 vue-i18n 实例时失效。
 */
export function useWorkspaceI18n(): WorkspaceI18n {
  const pluginSDK = inject<WorkspacePluginSdkI18n | null>('pluginSDK', null)

  function t(key: string, fallback = key, params?: WorkspaceI18nParams): string {
    try {
      const translated = pluginSDK?.i18n?.(key, params)
      if (translated && translated !== key) return translated
    } catch {
      // 独立预览环境不一定装配宿主 i18n。
    }
    return interpolate(fallback, params)
  }

  return { t }
}

function interpolate(template: string, params?: WorkspaceI18nParams): string {
  if (!params) return template
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, key) => (
    Object.prototype.hasOwnProperty.call(params, key) ? String(params[key]) : match
  ))
}
