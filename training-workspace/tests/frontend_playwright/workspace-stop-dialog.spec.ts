import { expect, test, type Page } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import { resolve, sep } from 'node:path'

const pluginId = 'training-workspace'
const base = '/api/plugins/' + pluginId
const url = '/plugins/' + pluginId + '/sessions'
const pluginRoot = resolve(__dirname, '../../frontend')
const project = { id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', name: '测试项目' }
const template = { id: 'a9d410ae-060d-4a77-9163-f0cf15cb3655', name: 'code-server', version: 3, architectures: ['x86_64'], rollout_state: 'active' }
const workspaceId = '76805f10-386a-46b1-b94e-eddf28a813b4'
const sessionMenu = {
  plugin_id: pluginId, plugin_name: 'Training Workspace', component_name: 'WorkspaceManager', component_type: 'page',
  entry_file: 'WorkspaceManager.vue', route_path: url, menu_title: '编辑会话运行管理', menu_title_key: 'training_workspace.menu.sessions',
  menu_icon: 'mdi-monitor-edit', menu_order: 98, required_permission: 'plugin.manage', menu_section: 'training',
  menu_parent: 'workspace-runtime', menu_parent_title: '开发工作区', menu_parent_icon: 'mdi-server', menu_parent_order: 99,
  frontend_dependencies: ['vue-router','vue-i18n'],
}
const apiData = (data: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify({ status: 1, data }) })

async function setup(page: Page, dirty = false, cardFixture = false) {
  const calls: any[] = []
  let workspace = {
    id: workspaceId, project_id: project.id, project_name: project.name,
    name: dirty ? 'private-editor-with-an-extremely-long-unbroken-workspace-name-for-mobile-testing-123456789' : 'private-editor-2',
    state: 'running', desired_state: 'running', runtime_pool_id: '2ce19b4b-8a20-4b93-ae9e-20457f88456b',
    runtime_template_version_id: template.id, resource_class: 'standard-2c4g', can_resize: true, version: 4,
    owner_user_id: 12, owner_name: '测试用户', owner_email: 'fixture@example.test',
    idle_timeout_seconds: 1800, max_runtime_seconds: 43200,
    last_activity_at: null, last_started_at: null, idle_deadline: null,
    max_run_deadline: dirty ? new Date(Date.now() - 60_000).toISOString() : null,
    storage_logical_bytes: 0, storage_physical_bytes: 0, storage_inodes: 0, storage_usage_generation: 0,
    storage_measured_at: null, storage_status: 'unknown', storage_freshness: 'unknown',
    disk_quota_bytes: 20 * 1024 ** 3, disk_quota_inodes: 100000,
    dirty_state: dirty ? 'dirty' : 'clean', unsaved_file_count: dirty ? 2 : 0, git_change_count: 1,
    active_terminal_count: 1, active_task_count: dirty ? 2 : 0, debug_active: dirty,
    runtime_status_at: null, updated_at: new Date().toISOString(),
  }
  await page.route('**/api/**', async route => {
    const pathname = new URL(route.request().url()).pathname
    if (!pathname.startsWith('/api/')) return route.continue()
    if (pathname === '/api/install/status') return route.fulfill(apiData({ installed: true }))
    if (pathname === '/api/auth/status') return route.fulfill(apiData({ authenticated: true, user_id: 42 }))
    if (pathname === '/api/users/me') return route.fulfill(apiData({ id: 42, userName: 'fixture', realName: 'Fixture', enable2FA: false, isNewUser: false, permissions: ['plugin.manage','setting.manage'] }))
    if (pathname === '/api/settings/server-config') return route.fulfill(apiData({ init: true, installed: true, webSite_name: 'Tenon' }))
    if (pathname === '/api/plugins/') return route.fulfill(apiData([{ id: pluginId, name: 'Training Workspace', status: 'enabled', desired_status: 'enabled', loaded: true }]))
    if (pathname === '/api/plugins/components' || pathname === base + '/frontend') return route.fulfill(apiData([sessionMenu]))
    if (pathname.startsWith(base + '/static/')) {
      const rel = decodeURIComponent(pathname.slice((base + '/static/').length))
      const file = resolve(pluginRoot, rel)
      if (!file.startsWith(pluginRoot + sep) || !/\.(vue|ts|json|css)$/.test(file)) return route.fulfill({ status: 404 })
      try { return route.fulfill({ status: 200, contentType: 'text/plain', body: await readFile(file, 'utf8') }) }
      catch { return route.fulfill({ status: 404 }) }
    }
    if (pathname === base + '/admin/workspaces') {
      const names = [
        'private-editor-12-v2-uBRYwFcCXmWh2yBeKjxo1-long',
        'private-editor-12',
        'user-defined-long-workspace-name-that-must-remain-inspectable-1234567890',
      ]
      const items = cardFixture ? names.map((name, index) => ({
        ...workspace,
        id: `76805f10-386a-46b1-b94e-eddf28a813b${index + 4}`,
        name,
        state: 'stopped',
        desired_state: 'stopped',
        resource_class: index < 2 ? 'private-editor-default' : workspace.resource_class,
        runtime_pool_name: 'Panel Local',
        runtime_placement_available: true,
      })) : [workspace]
      return route.fulfill(apiData({
        projects: [project],
        templates: [cardFixture ? { ...template, name: 'environment-28d2a33a-390a-4ae9-a9c1-4e54bd2c56cd', version: 1 } : template],
        runtime_pools: [],
        items,
      }))
    }
    if (pathname === base + '/projects/' + project.id + '/workspaces/' + workspaceId && route.request().method() === 'GET') {
      return route.fulfill(apiData({ ...workspace, stop_intent: { workspace_version: workspace.version, token: 'a'.repeat(43) } }))
    }
    if (pathname === base + '/projects/' + project.id + '/workspaces/' + workspaceId + '/stop') {
      calls.push(route.request().postDataJSON()); workspace = { ...workspace, state: 'stopped', desired_state: 'stopped' }
      return route.fulfill(apiData({ workspace }))
    }
    return route.fulfill(apiData([]))
  })
  await page.goto('/login')
  await page.evaluate(() => {
    const token = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.signature'
    localStorage.setItem('tenon-locale', 'zh-CN')
    localStorage.setItem('tenon-theme', 'system')
    localStorage.setItem('authStorageMode', 'session')
    sessionStorage.setItem('accessToken', token)
    sessionStorage.setItem('loginStatus', 'true')
    localStorage.setItem('accessToken', token)
    localStorage.setItem('loginStatus', 'true')
  })
  await page.goto(cardFixture ? url : url + '?action=stop&workspace=' + workspaceId)
  return calls
}

async function verifyLayout(page: Page, viewportWidth: number) {
  const dialog = page.getByRole('dialog').filter({ has: page.getByTestId('stop-recoverable') })
  await expect(dialog).toBeVisible({ timeout: 45_000 })
  const card = dialog.locator('.workspace-stop')
  const box = (await card.boundingBox())!
  expect(box.x).toBeGreaterThanOrEqual(0)
  expect(box.x + box.width).toBeLessThanOrEqual(viewportWidth)
  for (const name of ['stop-recoverable', 'stop-non-recoverable']) {
    const result = await dialog.getByTestId(name).evaluate(el => {
      const ul = el.querySelector('ul')!
      const li = ul.querySelector('li')!
      const a = el.getBoundingClientRect(), b = ul.getBoundingClientRect(), c = li.getBoundingClientRect()
      return { group: a.left, list: b.left, text: c.left, padding: parseFloat(getComputedStyle(ul).paddingInlineStart), marker: getComputedStyle(li, '::marker').color, scroll: ul.scrollWidth, client: ul.clientWidth }
    })
    expect(result.list).toBeGreaterThan(result.group)
    expect(result.text - result.list).toBeGreaterThanOrEqual(16)
    expect(result.padding).toBeGreaterThanOrEqual(16)
    expect(result.scroll).toBeLessThanOrEqual(result.client + 1)
  }
  const keptMarker = await dialog.getByTestId('stop-recoverable').locator('li').first().evaluate(el => getComputedStyle(el, '::marker').color)
  const lostMarker = await dialog.getByTestId('stop-non-recoverable').locator('li').first().evaluate(el => getComputedStyle(el, '::marker').color)
  expect(keptMarker).not.toBe(lostMarker)
  return dialog
}

test.setTimeout(75_000)
test('actual plugin session stop dialog desktop clean / cancel safely', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 960 })
  await page.emulateMedia({ colorScheme: 'light' })
  const calls = await setup(page)
  const dialog = await verifyLayout(page, 1440)
  await expect(dialog.getByRole('heading', { name: '停止工作区“private-editor-2”' })).toBeVisible()
  await expect(dialog.getByText('终端进程、监听端口和内存中的变量')).toBeVisible()
  await expect(dialog.getByRole('button', { name: '确认停止' })).toBeEnabled()
  await page.screenshot({ path: testInfo.outputPath('stop-desktop-light.png'), animations: 'disabled' })
  await dialog.getByRole('button', { name: '取消' }).click()
  await expect(dialog).not.toBeVisible()
  expect(calls).toHaveLength(0)
})

test('actual plugin stop dialog mobile dark long name / active and forced / acknowledgement', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.emulateMedia({ colorScheme: 'dark' })
  const calls = await setup(page, true)
  const dialog = await verifyLayout(page, 390)
  await expect(page.locator('.v-application')).toHaveClass(/v-theme--dark/)
  await expect(dialog.getByText('当前为强制停止（max-run 或安全策略），未保存的修改可能丢失。')).toBeVisible()
  await expect(dialog.getByText('检测到 2 个活动任务和调试会话。')).toBeVisible()
  const confirm = dialog.getByRole('button', { name: '确认停止' })
  await expect(confirm).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('stop-mobile-dark-top.png'), animations: 'disabled' })
  await dialog.getByRole('checkbox').scrollIntoViewIfNeeded()
  await page.screenshot({ path: testInfo.outputPath('stop-mobile-dark-bottom.png'), animations: 'disabled' })
  await dialog.getByRole('checkbox').check()
  await expect(confirm).toBeEnabled()
  await confirm.click()
  await expect.poll(() => calls.length).toBe(1)
  expect(calls[0].expected_version).toBe(4)
  expect(calls[0].stop_intent).toBe('a'.repeat(43))
  expect(calls[0].allow_unsaved).toBe(true)
  expect(calls[0].operation_id).toBeTruthy()
  expect(calls[0].idempotency_key).toContain('workspace-stop:')
})


test('workspace card metadata stays aligned with long names on desktop and mobile', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1530, height: 960 })
  await page.emulateMedia({ colorScheme: 'light' })
  const calls = await setup(page, false, true)
  const cards = page.locator('.workspace-card')
  await expect(cards).toHaveCount(3, { timeout: 45_000 })
  for (const [width, height, theme] of [[1530, 960, 'light'], [390, 844, 'dark']] as const) {
    await page.setViewportSize({ width, height })
    await page.emulateMedia({ colorScheme: theme })
    await expect(page.locator('.v-application')).toHaveClass(new RegExp(`v-theme--${theme}`))
    const geometry = await cards.evaluateAll(elements => elements.map(card => {
      const meta = card.querySelector<HTMLElement>('.workspace-card__meta')!
      const environment = meta.querySelector<HTMLElement>('.workspace-card__meta-environment')!
      const pool = meta.querySelector<HTMLElement>('.workspace-card__meta-pool')!
      const placement = meta.querySelector<HTMLElement>('.workspace-card__meta-placement')!
      const text = environment.querySelector<HTMLElement>('.workspace-card__meta-text')!
      const hidden = environment.querySelector<HTMLElement>('.workspace-card__meta-hidden-name')
      return {
        metaHeight: meta.getBoundingClientRect().height,
        envY: environment.getBoundingClientRect().top,
        poolY: pool.getBoundingClientRect().top,
        placementRight: placement.getBoundingClientRect().right,
        metaRight: meta.getBoundingClientRect().right,
        title: environment.title,
        poolText: pool.textContent?.trim(),
        placementText: placement.textContent?.trim(),
        hiddenWidth: hidden?.getBoundingClientRect().width ?? null,
        textClient: text.clientWidth,
        textScroll: text.scrollWidth,
        overflow: getComputedStyle(text).textOverflow,
        cardScroll: card.scrollWidth,
        cardClient: card.clientWidth,
      }
    }))
    const height0 = geometry[0].metaHeight
    for (const entry of geometry) {
      expect(Math.abs(entry.envY - entry.poolY)).toBeLessThanOrEqual(1)
      expect(Math.abs(entry.metaHeight - height0)).toBeLessThanOrEqual(1)
      expect(entry.placementRight).toBeLessThanOrEqual(entry.metaRight + 1)
      expect(entry.poolText).toBe('Panel Local')
      expect(entry.placementText).toBe('(已分配)')
      expect(entry.cardScroll).toBeLessThanOrEqual(entry.cardClient + 1)
    }
    expect(geometry[0].hiddenWidth).toBe(1)
    expect(geometry[1].hiddenWidth).toBe(1)
    expect(geometry[0].title).toContain('private-editor-12-v2-')
    expect(geometry[2].title).toContain('user-defined-long-workspace-name')
    expect(geometry[2].textScroll).toBeGreaterThan(geometry[2].textClient)
    expect(geometry[2].overflow).toBe('ellipsis')
    await page.screenshot({ path: testInfo.outputPath(`cards-${theme}-${width}.png`), animations: 'disabled' })
  }
  expect(calls).toHaveLength(0)
})
