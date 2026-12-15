// @training-submit 训练任务提交页契约验收：既有实验的提交页可进入、
// 环境预设/入口命令字段与提交按钮就位；数据集版本深链（?datasetVersionId=）
// 的预勾选/拒绝契约（参数流产出值经 URL 进入页面，非硬编码）。
// 完整提交链（真实节点派发/容器/产物）由 live E2E 覆盖；本 spec 只锁页面契约，
// 不点击提交（避免真实消耗节点资源）。
// 需既有实验：参数 training_experiment_id 缺失时整阶段 SKIP（环境适配裁剪）。
import { expect } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pointResult'
import { loadParams } from './support/params'
import { DATASET_VERSION, datasetName } from './support/datasets'
import { loginAs } from './support/login'

const experimentId = String(loadParams()['training_experiment_id'] || '')
const prefillVersionId = String(loadParams()['dataset_version_id'] || '')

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

  test('提交页数据集版本深链预勾选（消费产出版本 UUID）', async ({ page }) => {
    test.skip(!experimentId,
      '验收参数 training_experiment_id 缺失：提交页需既有实验（完整提交链由 live E2E 覆盖）')
    test.skip(!prefillVersionId,
      '验收参数 dataset_version_id 缺失：版本回读点未产出（前置点被跳过或失败）')
    const name = datasetName()
    const base = `/plugins/training-core/experiments/${experimentId}/jobs/submit`

    // 负向对照：随机 UUID 必不匹配任何版本——畸形链接不得静默选中
    // （resolveDatasetVersionPrefill 的 invalid 分支，安全契约）
    await loginAs(page, 'admin')
    await page.goto(`${base}?datasetVersionId=${crypto.randomUUID()}`,
      { waitUntil: 'domcontentloaded' })
    await page.getByRole('heading', { name: /提交训练任务|Submit Training Job/ })
      .first().waitFor({ state: 'visible', timeout: 30_000 })
    await expect(page.locator('[data-test="dataset-version-prefill-error"]').first())
      .toBeVisible({ timeout: 60_000 })

    // 正向：参数流产出的 UUID 经深链进入提交页并被预勾选
    // （v-autocomplete multiple+chips 将所选项渲染为 chip，文案
    // 「数据集名 / 版本号」由 API 数据构造；实验须与该版本同项目，
    // 不同项目时页面展示 prefill 错误告警——断言在此直接失败并可诊断）
    await page.goto(`${base}?datasetVersionId=${prefillVersionId}`,
      { waitUntil: 'domcontentloaded' })
    await expect(page.locator('[data-test="dataset-version-prefill-error"]').first())
      .toBeHidden({ timeout: 60_000 })
    await expect(page.getByText(`${name} / ${DATASET_VERSION}`, { exact: true }).first())
      .toBeVisible({ timeout: 90_000 })
  })
})
