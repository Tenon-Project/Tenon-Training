// Training 域共享助手：项目列表/新建项目（真实 UI）/进入详情取项目 URL。
// 供 datasets / submit / idor 各 spec 复用，避免同一流程重复实现。
// 临时项目按运行名命名（跨轮稳定），随测试栈整体回收，不单独清理。
import { expect, type Locator, type Page } from '../../../../../../../../web_develop/node_modules/@playwright/test'
import { loginAs } from './login'
import { loadParams } from './params'

export const PROJECTS_PATH = '/plugins/training-core/projects'

/** 临时验收项目名（派生自运行名；项目名约束宽松，截断保稳定）。 */
export function projectName(): string {
  const runName = String(loadParams()['run_name'] || 'smtest')
  return `accproj${runName.replace(/-/g, '').slice(0, 8)}`
}

/** 登录 admin 并进入训练项目列表（等待页面标题渲染完成）。 */
export async function gotoProjects(page: Page): Promise<void> {
  await loginAs(page, 'admin')
  await page.goto(PROJECTS_PATH, { waitUntil: 'domcontentloaded' })
  await page.getByRole('heading', { name: /训练项目|Training Projects/ })
    .first().waitFor({ state: 'visible', timeout: 30_000 })
}

/** 按关键词过滤项目列表（客户端响应式过滤，填完即生效）。 */
export async function searchProjects(page: Page, keyword: string): Promise<void> {
  const box = page.locator('[data-test="training-projects-search"]').first()
  // 插件页冷启动/高负载下列表请求可超 20s（页面高负载实测），窗口从宽
  await box.waitFor({ state: 'visible', timeout: 60_000 })
  const input = (await box.locator('input').count()) > 0 ? box.locator('input').first() : box
  await input.fill(keyword)
  await page.waitForTimeout(500)
}

/** 按名称定位项目行（桌面端为 v-data-table 行，行内含项目名）。 */
export function projectRow(page: Page, name: string): Locator {
  return page.locator('tr', { hasText: name }).first()
}

/** 对话框字段填充：data-test 落在包裹层时用内部 input，直接落在 input 上则自填。 */
async function fillField(page: Page, dataTest: string, value: string): Promise<void> {
  const root = page.locator(`[data-test="${dataTest}"]`).first()
  await root.waitFor({ state: 'visible', timeout: 15_000 })
  const input = root.locator('input').first()
  if (await input.count() > 0) {
    await input.fill(value)
  } else {
    await root.fill(value)
  }
}

/** 真实 UI 新建项目（名称 + GPU 配额；其余字段取默认/留空）。 */
export async function createProject(page: Page, name: string, quota: string = '10'): Promise<void> {
  await page.getByRole('button', { name: /新建项目|Create Project/ }).first().click()
  const title = page.getByRole('heading', { name: /新建训练项目|Create Training Project/ })
  await title.waitFor({ state: 'visible', timeout: 15_000 })
  await fillField(page, 'training-project-name', name)
  await fillField(page, 'training-project-quota', quota)
  await page.locator('[data-test="training-project-submit"]').first().click()
  // 提交后等待对话框关闭。高负载（验收栈 + pytest + 浏览器并发）下项目
  // 创建 API 响应可超 30s（真实事件：20261215-153611 轮 training_projects_create
  // 在此等待超时失败，截图证实提交按钮仍在转圈；同点前一轮通过）。
  // 预算对齐点级超时（120s），与登录/数据集等待同口径
  await title.waitFor({ state: 'hidden', timeout: 120_000 })
}

/** 确保临时项目存在（不存在则经真实 UI 创建），返回项目详情完整 URL。 */
export async function ensureProjectUrl(page: Page): Promise<string> {
  const name = projectName()
  await gotoProjects(page)
  await searchProjects(page, name)
  if ((await projectRow(page, name).count()) === 0) {
    await createProject(page, name)
    await searchProjects(page, name)
    // 创建成功后组件自动 load() 重拉列表；高负载下重拉可超 20s
    await expect(projectRow(page, name)).toBeVisible({ timeout: 60_000 })
  }
  await projectRow(page, name).click()
  await page.waitForURL(/\/plugins\/training-core\/projects\/[0-9a-f-]{36}/, { timeout: 30_000 })
  return page.url()
}
