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
