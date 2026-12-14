// @training-idor 项目级 IDOR / 跨项目越权浏览器验收。
// 核心安全性质：非成员与不存在项目都不得泄露项目内容——
// 详情页显示错误 alert（非成员=无权访问；不存在=项目不存在）或整体 404，
// 且项目名等数据不渲染。详情页 tabs 在错误态仍渲染（禁用态），故不以其缺席作判据。
import { expect } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pageTiming'
import { loginAs } from './support/login'
import { ensureProjectUrl, projectName } from './support/projects'

const FAKE_UUID = '00000000-0000-4000-8000-000000000000'

test.describe('@training-idor 项目 IDOR', () => {
  test('不存在项目详情显示「不存在」错误态', async ({ page }) => {
    await loginAs(page, 'admin')
    await page.goto(`/plugins/training-core/projects/${FAKE_UUID}`, { waitUntil: 'domcontentloaded' })
    await expect(page.getByText(/项目不存在或已被删除|does not exist/i).first())
      .toBeVisible({ timeout: 30_000 })
  })

  test('非成员访问他人项目被拒且不泄露项目内容', async ({ page }) => {
    // admin 先拿到一个真实项目 URL（创建者只有 admin，dev1 必然非成员）
    await loginAs(page, 'admin')
    const projectUrl = await ensureProjectUrl(page)
    const projectNameText = projectName()

    // 新标签页以 dev1 登录；账号缺失时跳过（dev1 由宿主域套件 users 阶段供给）
    const fresh = await page.context().newPage()
    const loginOk = await loginAs(fresh, 'dev1')
      .then(() => true)
      .catch(() => false)
    if (!loginOk) {
      await fresh.close()
      test.skip(true, 'dev1 账号缺失：先运行宿主域套件（users 阶段）供给角色账号')
      return
    }
    await fresh.goto(projectUrl, { waitUntil: 'domcontentloaded' })
    const forbidden = fresh.getByText(/当前账号无权访问此项目|do not have permission/i).first()
    await expect(async () => {
      const denied = (await forbidden.isVisible().catch(() => false))
        || fresh.url().includes('/error/404')
      expect(denied).toBeTruthy()
    }).toPass({ timeout: 30_000 })
    // 数据不泄露：项目名不得出现在非成员视图
    await expect(fresh.getByText(projectNameText, { exact: true })).toHaveCount(0)
    await fresh.close()
  })
})
