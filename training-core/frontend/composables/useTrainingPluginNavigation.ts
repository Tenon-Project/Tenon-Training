import { inject } from 'vue'
import type { Router } from 'vue-router'

interface PluginPageMeta {
  plugin_id?: string
  pluginId?: string
  component_name?: string
  componentName?: string
  route_path?: string
  routePath?: string
  navigationRole?: string
}

interface PluginFrontendNavigationHost {
  listComponents?: (componentType: string) => Promise<unknown>
}

export type PluginPageTarget = {
  params: Readonly<Record<string, string>>
  query?: Readonly<Record<string, string>>
} & ({ pluginId: string; componentName: string; navigationRole?: never }
  | { navigationRole: string; pluginId?: never; componentName?: never })

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function textField(value: Record<string, unknown>, snakeKey: string, camelKey: string): string {
  const raw = value[snakeKey] ?? value[camelKey]
  return typeof raw === 'string' ? raw.trim() : ''
}

function asPluginPageMeta(value: unknown): PluginPageMeta | null {
  if (!isRecord(value)) return null
  const pluginId = textField(value, 'plugin_id', 'pluginId')
  const componentName = textField(value, 'component_name', 'componentName')
  const routePath = textField(value, 'route_path', 'routePath')
  if (!pluginId || !componentName || !routePath) return null
  const navigationRole = isRecord(value.props) && typeof value.props.navigation_role === 'string'
    ? value.props.navigation_role : ''
  return { plugin_id: pluginId, component_name: componentName, route_path: routePath, navigationRole }
}

/**
 * 用 manifest 中的路由模板生成目标路径，而不是让一个插件硬编码另一个插件的
 * 页面 URL。缺失参数或非插件路径均按不可导航处理。
 */
export function resolvePluginPageRoute(
  routeTemplate: string,
  params: Readonly<Record<string, string>>,
): string | null {
  const template = String(routeTemplate || '').trim()
  if (!template.startsWith('/plugins/')) return null
  let missingParameter = false
  const route = template.replace(/:([A-Za-z_][A-Za-z0-9_]*)/g, (_match, name: string) => {
    const value = params[name]
    if (!value) {
      missingParameter = true
      return ''
    }
    return encodeURIComponent(value)
  })
  return missingParameter || /:([A-Za-z_][A-Za-z0-9_]*)/.test(route) ? null : route
}

/**
 * 通过宿主公开的页面目录解析跨插件导航目标。领域页只声明目标插件和页面名，
 * 具体 URL 仍以对方 plugin manifest 为唯一事实来源。
 */
export function useTrainingPluginNavigation(router: Router) {
  const host = inject<PluginFrontendNavigationHost | null>('pluginFrontendHost', null)

  async function resolvePluginPage(target: PluginPageTarget, canNavigate: () => boolean = () => true): Promise<string | null> {
    if (!canNavigate()) return null
    if (!host?.listComponents) return null
    const response = await host.listComponents('page')
    if (!canNavigate()) return null
    if (!Array.isArray(response)) return null
    const pages = response
      .map(asPluginPageMeta)
      .filter(item => item && (target.navigationRole
        ? item.navigationRole === target.navigationRole
        : item.plugin_id === target.pluginId && item.component_name === target.componentName))
    if (pages.length !== 1) return null
    const page = pages[0]
    if (!page?.route_path) return null
    const route = resolvePluginPageRoute(page.route_path, target.params)
    return canNavigate() ? route : null
  }

  async function navigateToPluginPage(target: PluginPageTarget, canNavigate: () => boolean = () => true, authorize: (path: string) => void = () => undefined): Promise<boolean> {
    const route = await resolvePluginPage(target, canNavigate)
    if (!route) return false
    if (!canNavigate()) return false
    authorize(route)
    await router.push(target.query ? { path: route, query: { ...target.query } } : route)
    return true
  }

  return { navigateToPluginPage, resolvePluginPage }
}
