import { readFileSync } from 'node:fs'
import { expect, test, type Page } from '../../../../../../web_develop/node_modules/@playwright/test'

interface Account { username: string; password: string }

async function login(page: Page): Promise<string> {
  if (process.env.TRAINING_E2E_DISPOSABLE !== '1') throw new Error('需要一次性验收环境')
  const accountsFile = process.env.TRAINING_E2E_ACCOUNTS_FILE
  if (!accountsFile) throw new Error('需要私有验收账户文件')
  const accounts = JSON.parse(readFileSync(accountsFile, 'utf8')) as Record<string, Account>
  const account = accounts.apiadmin
  if (!account) throw new Error('缺少验收身份')
  await page.goto('/login')
  await page.getByRole('textbox', { name: '账户', exact: true }).fill(account.username)
  await page.getByRole('textbox', { name: '密码', exact: true }).fill(account.password)
  const authenticated = page.waitForResponse(response => response.url().endsWith('/api/auth/login') && response.request().method() === 'POST')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  const envelope = await (await authenticated).json()
  expect(envelope.status).toBe(1)
  expect(typeof envelope.data.access).toBe('string')
  await expect(page).not.toHaveURL(/\/login/)
  return envelope.data.access
}

test('管理员通过页面上传数据集并在刷新后读取持久版本', async ({ page }) => {
  const projectId = process.env.TRAINING_E2E_PROJECT_ID
  if (!projectId) throw new Error('需要 TRAINING_E2E_PROJECT_ID')
  const token = await login(page)
  const datasetName = '浏览器数据集-' + Date.now()
  const version = 'v' + Date.now()
  let datasetId = ''

  try {
    await page.goto('/plugins/training-core/projects/' + projectId)
    await expect(page.getByRole('tab', { name: '数据集', exact: true })).toBeVisible({ timeout: 60_000 })
    await page.getByRole('tab', { name: '数据集', exact: true }).click()
    await expect(page.locator('.training-datasets')).toBeVisible({ timeout: 30_000 })
    await page.getByRole('button', { name: '上传数据', exact: true }).click()
    await expect(page.getByRole('heading', { name: '新建数据集', exact: true })).toBeVisible()
    await page.locator('[data-test="dataset-upload-name"] input').fill(datasetName)
    await page.locator('[data-test="dataset-upload-version"] input').fill(version)
    await page.locator('.dataset-upload input[type="file"]').first().setInputFiles({
      name: 'samples.csv',
      mimeType: 'text/csv',
      buffer: Buffer.from('image,label\nsample-1,cat\nsample-2,dog\n'),
    })
    await expect(page.locator('.dataset-upload__selected')).toContainText('samples.csv')
    const reserved = page.waitForResponse(response => response.url().endsWith('/datasets/reserve') && response.request().method() === 'POST')
    // 提交响应必须是有界等待：上传阶段若因对象存储网关错误失败，commit-upload
    // 根本不会发出；沿用全局测试超时会把“上传失败”误报成 240 秒超时并掩盖真因。
    const committed = page.waitForResponse(response => response.url().endsWith('/commit-upload') && response.request().method() === 'POST', { timeout: 60_000 })
    await page.locator('[data-test="dataset-upload-web-submit"]').click()
    const reserveResponse = await reserved
    expect(reserveResponse.status()).toBe(201)
    const reserveEnvelope = await reserveResponse.json()
    expect(reserveEnvelope.status).toBe(1)
    datasetId = reserveEnvelope.data.id
    expect(datasetId).toMatch(/^[0-9a-f-]{36}$/)
    const commitResponse = await committed
    expect(commitResponse.status()).toBe(201)
    const commitEnvelope = await commitResponse.json()
    expect(commitEnvelope.status).toBe(1)
    expect(commitEnvelope.data.version).toBe(version)
    await expect(page.getByRole('heading', { name: '新建数据集', exact: true })).toHaveCount(0)
    await expect(page.getByText(datasetName, { exact: true }).filter({ visible: true })).toBeVisible()

    const versions = await page.request.get('/api/plugins/training-core/projects/' + projectId + '/datasets/' + datasetId + '/versions?page=1&pageSize=10', {
      headers: { Authorization: 'Bearer ' + token },
    })
    expect(versions.status()).toBe(200)
    const versionEnvelope = await versions.json()
    expect(versionEnvelope.status).toBe(1)
    expect(versionEnvelope.data.list.some((item: { version: string }) => item.version === version)).toBe(true)

    await page.reload()
    await page.getByRole('tab', { name: '数据集', exact: true }).click()
    await expect(page.getByText(datasetName, { exact: true }).filter({ visible: true })).toBeVisible({ timeout: 30_000 })
    await page.screenshot({ path: '../../../../.codex-artifacts/training-audit-20261102/dataset-upload-final.png', fullPage: true })
  } finally {
    if (datasetId) {
      // 清理必须自带超时预算：它在 finally 中执行，若沿用全局超时会把
      // 上传阶段的主错误替换成“清理请求超时”，使失败原因不可诊断。
      const deleted = await page.request.post('/api/plugins/training-core/datasets/' + datasetId + '/delete', {
        headers: { Authorization: 'Bearer ' + token },
        data: {},
        timeout: 30_000,
      })
      expect([200, 202]).toContain(deleted.status())
    }
  }
})
