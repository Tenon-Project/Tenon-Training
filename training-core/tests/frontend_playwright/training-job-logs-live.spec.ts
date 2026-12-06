import { readFileSync, statSync } from 'node:fs'
import { expect, test, type Page } from '../../../../web_develop/node_modules/@playwright/test'

async function login(page: Page, role: string): Promise<void> {
  const path = process.env.TRAINING_E2E_ACCOUNTS_FILE
  if (process.env.TRAINING_E2E_DISPOSABLE !== '1' || !path || (statSync(path).mode & 0o077)) throw new Error('需要私有临时验收账户')
  const accounts = JSON.parse(readFileSync(path, 'utf8')) as Record<string, { username: string; password: string }>
  const account = accounts[role]
  if (!account) throw new Error('缺少验收身份')
  await page.goto('/login')
  await page.getByRole('textbox', { name: '账户', exact: true }).fill(account.username)
  await page.getByRole('textbox', { name: '密码', exact: true }).fill(account.password)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page).not.toHaveURL(/\/login/)
}

function jobUrl(): string {
  const id = process.env.TRAINING_LOG_E2E_JOB_ID
  if (!id || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(id)) throw new Error('需要本轮真实任务 ID')
  return `/plugins/training-core/jobs/${id}?tab=logs`
}

const needle = process.env.TRAINING_LOG_E2E_NEEDLE || 'unrecognized arguments'
function historyReady(page: Page) {
  return page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.pathname === '/api' + jobUrl().split('?')[0] + '/logs' && url.searchParams.get('stream') === 'all'
  })
}
for (const width of [1440, 834, 390]) {
  for (const theme of ['light', 'dark']) {
    test(`真实 stderr、导出、清空、刷新与布局 ${width}px ${theme}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await login(page, 'apiadmin')
      const liveTickets: string[] = []
      page.on('request', request => {
        if (new URL(request.url()).pathname.endsWith('/log-stream-ticket')) liveTickets.push('ticket')
      })
      const toggle = page.getByRole('button', { name: theme === 'dark' ? '切换到暗色模式' : '切换到浅色模式', exact: true })
      if (await toggle.isVisible()) await toggle.click()
      const loaded = historyReady(page)
      await page.goto(jobUrl())
      expect((await loaded).status()).toBe(200)
      const logs = page.getByRole('region', { name: '日志', exact: true })
      const output = logs.locator('pre')
      await expect(output).toContainText(needle)
      expect(liveTickets).toEqual([])
      await expect(logs.getByRole('progressbar')).toHaveCount(0)
      expect(await output.textContent()).not.toContain(String.fromCharCode(27))
      expect(await logs.getAttribute('class')).not.toContain('v-card')
      const bounds = await logs.boundingBox()
      expect(bounds).not.toBeNull()
      expect(bounds!.x).toBeGreaterThanOrEqual(0)
      expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(width + 1)
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      const downloaded = page.waitForEvent('download')
      await logs.getByRole('button', { name: '导出日志', exact: true }).click()
      const file = await (await downloaded).path()
      expect(file).toBeTruthy()
      const exported = readFileSync(file!, 'utf8')
      expect(exported).toContain(needle)
      expect(exported).not.toContain(String.fromCharCode(27))
      await logs.getByRole('button', { name: '清空', exact: true }).press('Enter')
      await expect(output).toHaveCount(0)
      const restored = historyReady(page)
      await page.reload()
      expect((await restored).status()).toBe(200)
      await expect(output).toContainText(needle)
      await page.getByRole('tab', { name: '概览', exact: true }).click()
      await page.goBack()
      await expect(output).toContainText(needle)
      await page.screenshot({ path: `../.codex-artifacts/training-audit-20261101/logs-${width}-${theme}.png`, fullPage: true, animations: 'disabled' })
    })
  }
}

for (const role of ['member', 'noperm']) {
  test(`无任务权限的 ${role} 深链不显示日志`, async ({ page }) => {
    await login(page, role)
    await page.goto(jobUrl())
    await expect(page.getByRole('heading', { name: '404', exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: '导出日志', exact: true })).toHaveCount(0)
    await expect(page.getByText(needle, { exact: false })).toHaveCount(0)
  })
}

for (const width of [1440, 390]) {
  test(`运行定义冻结后的节点、日志和刷新 ${width}px`, async ({ page }) => {
    const runId = process.env.TRAINING_FROZEN_PIPELINE_RUN_ID
    test.skip(!runId, '需要本轮真实冻结运行')
    expect(runId).toMatch(/^[a-f0-9-]{36}$/)
    await page.setViewportSize({ width, height: 900 })
    await login(page, 'apiadmin')
    await page.goto(`/plugins/training-core/pipeline-runs/${runId}`)
    const heading = page.getByRole('heading', { level: 1 })
    await expect(heading).toHaveText(/^原始运行-/)
    const originalName = await heading.textContent()
    await expect(page.getByText('后续版本', { exact: true })).toHaveCount(0)
    await page.getByRole('tab', { name: '节点', exact: true }).click()
    const rows = page.locator('.training-pipeline-run-detail__step-table tbody tr')
    await expect(rows).toHaveCount(3)
    for (const [index, key] of ['source', 'branch', 'tail'].entries()) {
      await expect(rows.nth(index).locator('strong')).toHaveText(key)
      await expect(rows.nth(index)).toContainText(index === 0 ? '已完成' : '已跳过')
      await expect(rows.nth(index)).toContainText('0 / 0')
    }
    await page.getByRole('tab', { name: '日志', exact: true }).click()
    const output = page.getByRole('region', { name: '日志', exact: true }).locator('pre')
    await expect(output).toContainText('FROZEN_SOURCE_COMPLETED')
    await page.reload()
    await expect(heading).toHaveText(originalName!)
    await expect(output).toContainText('FROZEN_SOURCE_COMPLETED')
    await page.getByRole('tab', { name: '节点', exact: true }).click()
    await expect(rows).toHaveCount(3)
    await expect(page.getByText('新名称-source', { exact: true })).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await page.screenshot({ path: `../.codex-artifacts/training-audit-20261101/snapshot-nodes-${width}.png`, fullPage: true, animations: 'disabled' })
  })

  test(`真实流水线失败日志、预览入口与刷新返回 ${width}px`, async ({ page }) => {
    const runId = process.env.TRAINING_LOG_PIPELINE_RUN_ID
    const jobId = process.env.TRAINING_LOG_PIPELINE_JOB_ID
    test.skip(!runId || !jobId, '需要本轮真实运行的流水线与任务')
    expect(runId).toMatch(/^[a-f0-9-]{36}$/)
    expect(jobId).toMatch(/^[a-f0-9-]{36}$/)
    await page.setViewportSize({ width, height: 900 })
    await login(page, 'apiadmin')
    const liveTickets: string[] = []
    page.on('request', request => {
      if (new URL(request.url()).pathname.endsWith('/log-stream-ticket')) liveTickets.push('ticket')
    })
    const ready = () => page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.pathname === `/api/plugins/training-core/jobs/${jobId}/logs` && url.searchParams.get('stream') === 'all'
    })
    const loaded = ready()
    await page.goto(`/plugins/training-core/pipeline-runs/${runId}?filter=kept#result`)
    expect((await loaded).status()).toBe(200)
    const logs = page.getByRole('region', { name: '日志', exact: true })
    await expect(logs.locator('pre')).toContainText('PIPELINE_CUDA_READY')
    await expect(logs.locator('pre')).toContainText('unrecognized arguments')
    expect(liveTickets).toEqual([])
    const open = page.getByRole('button', { name: '打开完整日志', exact: true })
    await expect(open).toHaveCount(1)
    const full = ready()
    await open.click()
    expect((await full).status()).toBe(200)
    await expect(page.getByRole('tab', { name: '日志', exact: true })).toHaveAttribute('aria-selected', 'true')
    expect(new URL(page.url()).searchParams.get('filter')).toBe('kept')
    expect(new URL(page.url()).searchParams.get('tab')).toBe('logs')
    expect(new URL(page.url()).hash).toBe('#result')
    await expect(logs.getByRole('button', { name: '导出日志', exact: true })).toBeVisible()
    const restored = ready()
    await page.reload()
    expect((await restored).status()).toBe(200)
    await expect(logs.locator('pre')).toContainText('unrecognized arguments')
    await page.goBack()
    await expect(page.getByRole('button', { name: '打开完整日志', exact: true })).toHaveCount(1)
    await page.goForward()
    await expect(logs.getByRole('button', { name: '导出日志', exact: true })).toBeVisible()
    expect(liveTickets).toEqual([])
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await page.screenshot({ path: `../.codex-artifacts/training-audit-20261101/pipeline-logs-${width}.png`, fullPage: true, animations: 'disabled' })
  })
}
