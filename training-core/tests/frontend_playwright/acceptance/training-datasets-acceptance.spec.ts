// @training-datasets 数据集浏览器验收：详情内数据集 tab / Web 直传新建数据集闭环。
// 上传管线：reserve → 分片直传 → commit-upload（201 建版本）；成功标志为
// 「数据集已上传」snackbar + 列表出现同名条目。临时数据集按运行名命名，幂等复用。
import { Buffer } from 'node:buffer'
import { expect, type Page } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pageTiming'
import { loadParams } from './support/params'
import { ensureProjectUrl } from './support/projects'

const runName = String(loadParams()['run_name'] || 'smtest')
const DS_NAME = `accds${runName.replace(/-/g, '').slice(0, 8)}`
const DS_VERSION = 'v1.0.0'
const SAMPLE_CSV = 'image,label\nsample-1,cat\nsample-2,dog\n'

/** 数据集列表条目（含数据集名；兼容默认卡片视图与表格行两种视图契约）。 */
function datasetRow(page: Page, name: string) {
  return page.locator('.dataset-hub-card__name, table tbody tr', { hasText: name }).first()
}

/** 进入项目详情并切换到数据集 tab（等待列表就绪：空态或条目）。 */
async function gotoDatasetsTab(page: Page): Promise<void> {
  const url = await ensureProjectUrl(page)
  await page.goto(url, { waitUntil: 'domcontentloaded' })
  await page.getByRole('tab', { name: /数据集|Datasets/ }).first().click()
  const empty = page.getByText(/还没有数据集|No datasets yet/).first()
  await expect(async () => {
    const emptyVisible = await empty.isVisible().catch(() => false)
    expect(emptyVisible || (await datasetRow(page, DS_NAME).count()) > 0
      || (await page.locator('.dataset-hub-card__name, table tbody tr').count()) > 0).toBeTruthy()
  }).toPass({ timeout: 30_000 })
}

test.describe('@training-datasets 数据集', () => {
  test('数据集 tab 渲染（嵌入项目详情）', async ({ page }) => {
    await gotoDatasetsTab(page)
    // 新建入口：嵌入模式在工具栏，空态时列表区也有——二者其一可见即可
    const create = page.getByRole('button', { name: /新建数据集|Create Dataset/ })
    await expect(create.first()).toBeVisible()
  })

  test('Web 直传新建数据集闭环（文件 → 上传并提交 → 列表可见）', async ({ page }) => {
    await gotoDatasetsTab(page)
    if ((await datasetRow(page, DS_NAME).count()) > 0) {
      // 幂等：跨轮复用已上传数据集，直接断言可见
      await expect(datasetRow(page, DS_NAME)).toBeVisible()
      return
    }
    await page.getByRole('button', { name: /新建数据集|Create Dataset/ }).first().click()
    const title = page.getByRole('heading', { name: /新建数据集|New Dataset/ })
    await title.waitFor({ state: 'visible', timeout: 15_000 })

    // 名称 + 版本号
    const nameField = page.locator('[data-test="dataset-upload-name"] input, #dataset-upload-name').first()
    await nameField.fill(DS_NAME)
    const versionField = page.locator('[data-test="dataset-upload-version"] input, #dataset-upload-version').first()
    await versionField.fill(DS_VERSION)
    // 上传方式显式选 Web 直传（默认即 Web，点击为幂等兜底）
    const webMethod = page.getByRole('button', { name: /Web 直传|Web Direct Upload/ }).first()
    if (await webMethod.count() > 0) await webMethod.click()

    // 文件选择（隐藏 input，setInputFiles 直接注入）
    const file = { name: 'samples.csv', mimeType: 'text/csv', buffer: Buffer.from(SAMPLE_CSV) }
    const fileInput = page.locator('.dataset-upload input[type="file"]').first()
    if (await fileInput.count() > 0) {
      await fileInput.setInputFiles(file)
    } else {
      await page.locator('input[type="file"]').first().setInputFiles(file)
    }
    await page.locator('[data-test="dataset-upload-web-submit"]').first().click()

    // 成功：snackbar + 列表出现同名行（reserve/分片/commit 管线，超时从宽）
    await expect(page.getByText(/数据集已上传|Dataset uploaded/).first())
      .toBeVisible({ timeout: 120_000 })
    await expect(datasetRow(page, DS_NAME)).toBeVisible({ timeout: 60_000 })
  })
})
