import { readFileSync } from 'node:fs'
import { expect, test, type Page } from '@playwright/test'

interface Account { username: string; password: string }

/** 仅在一次性本地验收服务中通过真实登录表单建立会话。 */
async function login(page: Page, identity: string): Promise<string> {
  if (process.env.TRAINING_E2E_DISPOSABLE !== '1') throw new Error('需要一次性验收环境')
  const accountsFile = process.env.TRAINING_E2E_ACCOUNTS_FILE
  if (!accountsFile) throw new Error('需要私有验收账户文件')
  const accounts = JSON.parse(readFileSync(accountsFile, 'utf8')) as Record<string, Account>
  const account = accounts[identity]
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
  await page.goto('/plugins/training-core/projects')
  if (identity === 'apiadmin') {
    await expect(page.getByRole('heading', { name: '训练项目', exact: true })).toBeVisible()
    await expect(page.getByRole('progressbar').filter({ visible: true })).toHaveCount(0)
  }
  return envelope.data.access
}

test.describe('项目活动列表', () => {
  const id = process.env.TRAINING_E2E_ACTIVITY_PROJECT
  test.skip(!id, '需要包含活动任务和实验的验收项目')
  for (const identity of ['apiadmin', 'member']) {
    test(`实验权限与任务定位 ${identity}`, async ({ page }) => {
      await login(page, identity)
      await page.goto(`/plugins/training-core/projects/${id}?tab=experiments`)
      const main = page.getByRole('main')
      const remove = main.getByRole('button', { name: '删除实验', exact: true })
      await expect(main.getByText(/^运行中\s+\d+$/).first()).toBeVisible()
      if (identity === 'apiadmin') {
        await remove.first().click()
        await expect(page.getByText(/确定删除实验/)).toBeVisible()
        await page.getByRole('button', { name: '取消', exact: true }).click()
        await expect(remove.first()).toBeEnabled()
      } else {
        await expect(remove).toHaveCount(0)
      }
      await page.getByRole('tab', { name: /^训练任务/ }).click()
      await expect(main.getByRole('button', { name: '提交训练任务' })).toHaveCount(0)
      const locate = main.getByRole('button', { name: '定位实验', exact: true }).first()
      await expect(locate).toBeVisible()
      await page.setViewportSize({ width: 390, height: 844 })
      await expect(main.locator('dt').filter({ hasText: /^所属实验$/ }).first()).toBeVisible()
      await locate.click()
      await expect(page).toHaveURL(/\/experiments\/[a-f0-9-]+/)
    })
  }
})

for (const width of [1440, 1024, 390]) {
  test(`真实创建、搜索、刷新、键盘操作与布局 ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await login(page, 'apiadmin')
    await expect(page.getByRole('heading', { name: '训练项目', exact: true })).toBeVisible()
    const name = `tc-browser-${width}-${Date.now()}`
    await page.getByRole('button', { name: '新建项目', exact: true }).click()
    await expect(page.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
    await page.getByRole('textbox', { name: '项目名称', exact: true }).fill(name)
    await page.locator('#training-project-quota').fill('1')
    const created = page.waitForResponse(response => response.url().endsWith('/projects/create') && response.request().method() === 'POST')
    await page.getByRole('button', { name: '保存', exact: true }).click()
    const response = await created
    expect(response.status()).toBe(201)
    const envelope = await response.json()
    expect(envelope.status).toBe(1)
    expect(envelope.data.name).toBe(name)
    await page.getByPlaceholder('搜索项目名称或描述').fill(name)
    await expect(page.getByText(name, { exact: true }).filter({ visible: true })).toHaveCount(1)
    await page.reload()
    await page.getByPlaceholder('搜索项目名称或描述').fill(name)
    await expect(page.getByText(name, { exact: true }).filter({ visible: true })).toHaveCount(1)
    await page.getByPlaceholder('搜索项目名称或描述').fill('不存在-' + name)
    await expect(page.getByRole('heading', { name: '没有找到匹配的项目', exact: true })).toBeVisible()
    await page.getByRole('button', { name: '重置', exact: true }).click()
    await page.getByPlaceholder('搜索项目名称或描述').fill(name)
    const open = page.getByRole('button', { name: '打开', exact: true }).filter({ visible: true })
    await open.press('Enter')
    await expect(page).toHaveURL(new RegExp('/projects/' + envelope.data.id))
    await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
    await page.goBack()
    await expect(page.getByRole('heading', { name: '训练项目', exact: true })).toBeVisible()
    await page.getByPlaceholder('搜索项目名称或描述').fill(name)
    await expect(page.getByText(name, { exact: true }).filter({ visible: true })).toBeVisible()
    await page.screenshot({ path: `../.codex-artifacts/training-audit-20261028/screenshots/projects-live-${width}.png`, fullPage: true })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    const dark = page.getByRole('button', { name: '切换到暗色模式', exact: true })
    if (await dark.isVisible()) await dark.click()
    await expect(page.getByRole('button', { name: '切换到浅色模式', exact: true })).toBeVisible()
    await expect(page.getByText(name, { exact: true }).filter({ visible: true })).toBeVisible()
    await page.screenshot({ path: `../.codex-artifacts/training-audit-20261028/screenshots/projects-live-${width}-dark.png`, fullPage: true, animations: 'disabled' })
  })
}

test('无权限身份不能从受限深链进入项目列表', async ({ page }) => {
  await login(page, 'noperm')
  await expect(page.getByRole('heading', { name: '训练项目', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '新建项目', exact: true })).toHaveCount(0)
  await expect(page.getByRole('heading', { name: '404', exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: '返回首页', exact: true })).toBeVisible()
})

test('超过单页的真实项目仍可从列表检索并打开', async ({ page }) => {
  test.setTimeout(180_000)
  const token = await login(page, 'apiadmin')
  const prefix = `tc-volume-${Date.now()}`
  let firstId = ''
  for (let index = 0; index <= 200; index++) {
    const response = await page.request.post('/api/plugins/training-core/projects/create', {
      headers: { Authorization: `Bearer ${token}`, 'Idempotency-Key': `${prefix}-${index}` },
      data: { name: `${prefix}-${index}`, pool_total_gpu_hours: '0' },
    })
    expect(response.status()).toBe(201)
    const envelope = await response.json()
    expect(envelope.status).toBe(1)
    if (index === 0) firstId = envelope.data.id
  }
  const secondPage = await page.request.get('/api/plugins/training-core/projects?page=2&pageSize=200', {
    headers: { Authorization: `Bearer ${token}` },
  })
  expect(secondPage.status()).toBe(200)
  expect((await secondPage.json()).data.list.some((row: { id: string }) => row.id === firstId)).toBe(true)
  await page.reload()
  await page.getByPlaceholder('搜索项目名称或描述').fill(`${prefix}-0`)
  await expect(page.getByText(`${prefix}-0`, { exact: true }).filter({ visible: true })).toBeVisible()
  await page.getByRole('button', { name: '打开', exact: true }).filter({ visible: true }).click()
  await expect(page).toHaveURL(new RegExp('/projects/' + firstId))
})

test('普通成员只能读取已加入的项目并从列表进入详情', async ({ page }) => {
  const unvisitedPanels: string[] = []
  page.on('request', request => {
    if (['ProjectCodeWorkspace.vue', 'TrainingDatasetList.vue', 'TrainingEnvPresetList.vue'].some(name => request.url().includes(name))) {
      unvisitedPanels.push(request.url())
    }
  })
  const memberToken = await login(page, 'member')
  const me = await page.request.get('/api/users/me', { headers: { Authorization: `Bearer ${memberToken}` } })
  expect(me.status()).toBe(200)
  const memberId = (await me.json()).data.id
  expect(Number.isSafeInteger(memberId)).toBe(true)
  await page.getByRole('button', { name: '登出', exact: true }).click()
  await expect(page).toHaveURL(/\/login/)
  const administrator = await login(page, 'apiadmin')
  const name = `tc-member-${Date.now()}`
  const response = await page.request.post('/api/plugins/training-core/projects/create', {
    headers: { Authorization: `Bearer ${administrator}`, 'Idempotency-Key': name },
    data: { name, pool_total_gpu_hours: '0' },
  })
  expect(response.status()).toBe(201)
  const projectId = (await response.json()).data.id
  const membership = await page.request.post(`/api/plugins/training-core/projects/${projectId}/members/add`, {
    headers: { Authorization: `Bearer ${administrator}` }, data: { user_id: memberId, role: 'viewer' },
  })
  expect(membership.status()).toBe(201)
  await page.getByRole('button', { name: '登出', exact: true }).click()
  await expect(page).toHaveURL(/\/login/)
  await login(page, 'member')
  await expect(page.getByRole('heading', { name: '训练项目', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '新建项目', exact: true })).toHaveCount(0)
  await page.getByPlaceholder('搜索项目名称或描述').fill(name)
  await expect(page.getByText(name, { exact: true }).filter({ visible: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '删除项目', exact: true }).filter({ visible: true })).toHaveCount(0)
  await page.getByRole('button', { name: '打开', exact: true }).filter({ visible: true }).click()
  await expect(page).toHaveURL(new RegExp('/projects/' + projectId))
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  expect(unvisitedPanels).toEqual([])
  await page.reload()
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
})

test('管理员首次进入项目面板并关闭重开实验表单后真实创建', async ({ page }) => {
  test.setTimeout(120_000)
  const token = await login(page, 'apiadmin')
  const name = `tc-panels-${Date.now()}`
  const response = await page.request.post('/api/plugins/training-core/projects/create', {
    headers: { Authorization: `Bearer ${token}`, 'Idempotency-Key': name }, data: { name, pool_total_gpu_hours: '0' },
  })
  expect(response.status()).toBe(201)
  const projectId = (await response.json()).data.id
  await page.goto(`/plugins/training-core/projects/${projectId}`)
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  for (const [tab, marker] of [['代码', '.project-code-panel'], ['成员', '.project-members'], ['设置', '.project-settings'], ['数据集', '.training-datasets'], ['环境预设', '.training-envpresets']]) {
    await page.getByRole('tab', { name: tab, exact: true }).click()
    await expect(page.locator(marker).filter({ visible: true })).toBeVisible()
  }
  await page.getByRole('tab', { name: '实验', exact: true }).click()
  await page.getByRole('button', { name: '新建实验', exact: true }).first().click()
  await page.getByRole('textbox', { name: '实验名称', exact: true }).fill('训练验收实验')
  await page.getByRole('button', { name: '关闭', exact: true }).click()
  await page.getByRole('button', { name: '新建实验', exact: true }).first().click()
  await expect(page.getByRole('textbox', { name: '实验名称', exact: true })).toHaveValue('训练验收实验')
  const created = page.waitForResponse(result => result.url().endsWith(`/projects/${projectId}/experiments/create`) && result.request().method() === 'POST')
  await page.getByRole('button', { name: '保存', exact: true }).click()
  expect((await created).status()).toBe(201)
  await expect(page.getByText('训练验收实验', { exact: true }).filter({ visible: true })).toBeVisible()
  await page.reload()
  await expect(page.getByText('训练验收实验', { exact: true }).filter({ visible: true })).toBeVisible()
})
