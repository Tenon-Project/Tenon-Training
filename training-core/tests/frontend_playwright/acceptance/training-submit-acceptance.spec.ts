// @training-submit 训练任务提交页契约验收：既有实验的提交页可进入、
// 环境预设/入口命令字段与提交按钮就位。
// 完整提交链（真实节点派发/容器/产物）由 live E2E 覆盖；本 spec 只锁页面契约，
// 不点击提交（避免真实消耗节点资源）。
// 需既有实验：参数 training_experiment_id 缺失时整阶段 SKIP（环境适配裁剪）。
import { expect } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pageTiming'
import { loadParams } from './support/params'
import { loginAs } from './support/login'

const experimentId = String(loadParams()['training_experiment_id'] || '')

test.describe('@training-submit 提交页契约', () => {
  test('提交页渲染（环境预设/入口命令/提交按钮）', async ({ page }) => {
    test.skip(!experimentId,
      '验收参数 training_experiment_id 缺失：提交页需既有实验（完整提交链由 live E2E 覆盖）')
    await loginAs(page, 'admin')
    await page.goto(`/plugins/training-core/experiments/${experimentId}/jobs/submit`,
      { waitUntil: 'domcontentloaded' })
    await page.getByRole('heading', { name: /提交训练任务|Submit Training Job/ })
      .first().waitFor({ state: 'visible', timeout: 30_000 })
    await expect(page.getByLabel(/环境预设|Environment Preset/).first()).toBeVisible()
    await expect(page.getByLabel(/入口命令|Entrypoint/).first()).toBeVisible()
    await expect(page.getByRole('button', { name: /提交任务|Submit Job/ }).first()).toBeVisible()
  })
})
