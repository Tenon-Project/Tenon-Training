// @training-idor 项目级 IDOR / 跨项目越权浏览器验收。
// 核心安全性质：非成员与不存在项目都不得泄露项目内容——
// 详情页显示错误 alert（非成员=无权访问；不存在=项目不存在）或整体 404，
// 且项目名等数据不渲染。详情页 tabs 在错误态仍渲染（禁用态），故不以其缺席作判据。
// API 抽样：非成员直调项目资源接口（绕过 UI 层）必须 403 且响应体不泄露
// 项目名/数据集名（后端 IDORError 契约，前端只是其呈现面）。
import { expect } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pointResult'
import { loginAs } from './support/login'
import { ensureProjectUrl, projectName } from './support/projects'
import { datasetName } from './support/datasets'
import { bearerToken, projectIdFromUrl } from './support/api'

const FAKE_UUID = '00000000-0000-4000-8000-000000000000'
const API_PREFIX = '/api/plugins/training-core'

test.describe('@training-idor 项目 IDOR', () => {
  test('不存在项目详情显示「不存在」错误态', async ({ page }) => {
    await loginAs(page, 'admin')
    await page.goto(`/plugins/training-core/projects/${FAKE_UUID}`, { waitUntil: 'domcontentloaded' })
    // 详情 API 在高负载下可超 30s（页面停「加载中」骨架屏，错误态未渲染；
    // 真实事件：20261215-162651 轮本点在此超时失败，截图证实 spinner 仍转、
    // 前两轮同代码通过）。预算放宽到 90s，断言语义不变（须出现错误文案）
    await expect(page.getByText(/项目不存在或已被删除|does not exist/i).first())
      .toBeVisible({ timeout: 90_000 })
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

  test('API 越权抽样（非成员直调项目资源接口不泄露数据）', async ({ page }) => {
    // admin 取真实项目 UUID（运行期资源识别，不硬编码）
    await loginAs(page, 'admin')
    const projectUrl = await ensureProjectUrl(page)
    const projectId = projectIdFromUrl(projectUrl)
    const name = projectName()
    const dsName = datasetName()

    // dev1（非成员）新标签页登录；账号缺失时跳过（宿主域 users 阶段供给）
    const fresh = await page.context().newPage()
    const loginOk = await loginAs(fresh, 'dev1')
      .then(() => true)
      .catch(() => false)
    if (!loginOk) {
      await fresh.close()
      test.skip(true, 'dev1 账号缺失：先运行宿主域套件（users 阶段）供给角色账号')
      return
    }

    // 抽样两个项目资源接口（项目详情 + 数据集列表）：契约为 403
    // （后端 IDORError「不是项目成员」），且响应体不得泄露项目名/数据集名
    const header = { Authorization: await bearerToken(fresh) }
    for (const path of [
      `${API_PREFIX}/projects/${projectId}`,
      `${API_PREFIX}/projects/${projectId}/datasets?page=1&pageSize=200`,
    ]) {
      const res = await fresh.request.get(path, { headers: header })
      expect(res.status, `GET ${path} 应对非成员拒绝（期望 403，实际 ${res.status}）`)
        .toBe(403)
      const body = await res.text()
      expect(body, '项目名不得泄露进非成员响应体').not.toContain(name)
      expect(body, '数据集名不得泄露进非成员响应体').not.toContain(dsName)
    }
    await fresh.close()
  })
})
