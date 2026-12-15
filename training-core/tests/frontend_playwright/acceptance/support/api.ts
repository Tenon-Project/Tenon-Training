// Training 域共享助手：经浏览器会话的鉴权 API 读取（page.request + JWT 头）。
// 产品为 JWT 头认证（Authorization: Bearer，无会话 cookie）：page.request 不会
// 自动带鉴权头，token 需从页面存储取出后显式附加。用于运行期资源识别
// （数据集/版本 UUID 等内部标识不经 UI 呈现，只能经 API 回读）。
import { type Page } from '../../../../../../../../web_develop/node_modules/@playwright/test'

export type ApiRow = Record<string, string | number | boolean | null>
export type PaginatedData = { list: ApiRow[]; maxPage: number; currentPage: number }

/** 从页面存储取 access token（session 模式在 sessionStorage，持久模式在 localStorage）。 */
export async function bearerToken(page: Page): Promise<string> {
  const token = await page.evaluate((): string | null =>
    window.sessionStorage.getItem('accessToken') ?? window.localStorage.getItem('accessToken'))
  if (!token) {
    throw new Error('页面存储中无 access token：须先经 loginAs 完成真实 UI 登录')
  }
  return `Bearer ${token}`
}

/** 对训练插件 API 执行 GET 并校验统一信封（status=1），返回 data 载荷。 */
export async function getJson(page: Page, url: string): Promise<Record<string, unknown>> {
  const res = await page.request.get(url, { headers: { Authorization: await bearerToken(page) } })
  if (res.status() !== 200) {
    throw new Error(`API ${url} 返回 HTTP ${res.status()}：${(await res.text()).slice(0, 300)}`)
  }
  const body = (await res.json()) as { status: number; code?: string; message?: string; data: unknown }
  if (body.status !== 1 || typeof body.data !== 'object' || body.data === null) {
    throw new Error(`API ${url} 信封异常：status=${body.status} code=${body.code ?? ''} message=${body.message ?? ''}`)
  }
  return body.data as Record<string, unknown>
}

/** 项目详情 URL 中取项目 UUID（路由转换器只接受标准连字符 UUID）。 */
export function projectIdFromUrl(url: string): string {
  const match = url.match(/\/plugins\/training-core\/projects\/([0-9a-f-]{36})(?=[/?#]|$)/i)
  if (!match) {
    throw new Error(`项目详情 URL 中未找到项目 UUID：${url}`)
  }
  return match[1]
}
