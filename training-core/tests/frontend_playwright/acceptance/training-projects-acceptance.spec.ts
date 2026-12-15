// @training-projects 训练项目浏览器验收：列表渲染/新建项目/详情 tabs/搜索空态。
// 临时项目按运行名命名（跨轮幂等：存在即复用），随测试栈整体回收。
import { expect } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pointResult'
import {
  createProject,
  gotoProjects,
  projectName,
  projectRow,
  searchProjects,
} from './support/projects'

test.describe('@training-projects 训练项目', () => {
  test('项目列表页渲染（admin）', async ({ page }) => {
    await gotoProjects(page)
    const search = page.locator('[data-test="training-projects-search"]').first()
    await expect(search).toBeVisible()
    // 空栈显示空态；已有项目（跨轮复用）则显示行——两种终态都合法
    const empty = page.getByText(/还没有训练项目|No training projects yet/).first()
    const rows = page.locator('.training-projects__project-name')
    await expect(async () => {
      const emptyVisible = await empty.isVisible().catch(() => false)
      expect(emptyVisible || (await rows.count()) > 0).toBeTruthy()
    }).toPass({ timeout: 20_000 })
  })

  test('新建项目并进入详情（tabs 渲染）', async ({ page }) => {
    const name = projectName()
    await gotoProjects(page)
    await searchProjects(page, name)
    if ((await projectRow(page, name).count()) === 0) {
      await createProject(page, name)
    }
    // 创建后组件自动重拉列表；高负载下重拉可超 20s
    await expect(projectRow(page, name)).toBeVisible({ timeout: 60_000 })
    await projectRow(page, name).click()
    await page.waitForURL(/\/plugins\/training-core\/projects\/[0-9a-f-]{36}/, { timeout: 30_000 })
    // 详情 tabs：概览恒在；数据集/实验按 admin 权限应在
    await expect(page.getByRole('tab', { name: /概览|Overview/ }).first()).toBeVisible()
    await expect(page.getByRole('tab', { name: /数据集|Datasets/ }).first()).toBeVisible()
  })

  test('搜索无匹配显示无结果空态并可重置', async ({ page }) => {
    await gotoProjects(page)
    const gibberish = `zzz-no-match-${Date.now()}`
    await searchProjects(page, gibberish)
    await expect(page.getByText(/没有找到匹配的项目|No matching projects/).first())
      .toBeVisible({ timeout: 20_000 })
    await page.locator('[data-test="training-projects-reset"]').first().click()
    await expect(page.getByText(/没有找到匹配的项目|No matching projects/).first())
      .toBeHidden({ timeout: 20_000 })
  })
})
