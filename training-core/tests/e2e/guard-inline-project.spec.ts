import { expect, test } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import { resolve, sep } from 'node:path'
import { apiData, loginThroughUi } from './support/auth'

const plugin = 'training-core'
const root = resolve(process.cwd(), '../src/plugins/training/training-core/frontend')
const projectId = '123e4567-e89b-12d3-a456-426614174001'
const controlId = '123e4567-e89b-12d3-a456-426614174002'
const confirmationId = '123e4567-e89b-12d3-a456-426614174003'
const routePath = `/plugins/${plugin}/projects`
const pagePath = routePath
const meta = { plugin_id: plugin, plugin_name: 'Training Core', component_name: 'TrainingProjectsList', component_type: 'page',
  entry_file: 'TrainingProjectsList.vue', route_path: routePath, title: '训练项目',
  required_permission: 'plugin.training-core.project.read', frontend_dependencies: ['vue-router'] }
const user = { id: 9, userName: 'fixture', realName: 'Fixture', email: 'fixture@example.test',
  enable2FA: false, isNewUser: false, roleId: null, roleIds: [], roleName: null,
  permissions: ['guard.center.access', 'plugin.training-core.project.read', 'plugin.training-core.project.admin'] }
const project = { id: projectId, name: '隔离删除审批测试', can_manage_project: true,
  owner_user_id: 9, member_count: 1, experiment_count: 1, running_job_count: 0 }
const control = { ...project, id: controlId, name: '不受影响的对照项目' }

for (const scenario of ['immediate', 'failed', 'workspace'] as const) test('项目页本人确认 ' + scenario, async ({ page }, testInfo) => {
  const fail = scenario === 'failed'
  const workspace = scenario === 'workspace'
  test.setTimeout(120_000)
  await loginThroughUi(page, { user, redirectTo: '/' })
  await page.unrouteAll({ behavior: 'ignoreErrors' })
  let deleted = false
  let submissions = 0
  let confirms = 0
  let lists = 0
  let statusReads = 0
  let backgroundLists = 0
  let allowCompletion = false
  let failed = false
  const failureReason = '项目仍有工作区存储，请先停止并清理工作区'
  function deletionProgress(detailed = false) {
    const phase = failed ? 'failed' : !confirms ? 'awaiting_approval' : workspace ? 'workspaces' : 'awaiting_execution'
    return { phase, workspaces: { total: workspace ? 1 : 0, completed: 0 },
      recovery_points: { total: 0, completed: 0 }, repositories: { total: 0, completed: 0 },
      ...(detailed && workspace ? { items: [{ id: 'fixture-workspace', name: '已批准的测试工作区', phase: 'workspaces', step: 'ledger', completed: false }] } : {}),
      ...(failed && detailed ? { reason: failureReason } : {}) }
  }
  function deletionState() {
    return deleted ? 'deleted' : failed ? 'failed' : confirms ? (workspace ? 'reclaiming' : 'awaiting_execution') : submissions ? 'pending_approval' : null
  }
  await page.route(/^https?:\/\/[^/]+\/api\//, async route => {
    const path = new URL(route.request().url()).pathname
    const method = route.request().method()
    if (path === '/api/install/status') return route.fulfill(apiData({ installed: true }))
    if (path === '/api/auth/status') return route.fulfill(apiData({ authenticated: true, user_id: user.id }))
    if (path === '/api/users/me') return route.fulfill(apiData(user))
    if (path === '/api/settings/server-config') return route.fulfill(apiData({ init: true, installed: true, webSite_name: 'Tenon', forceTwoFactorBind: false }))
    if (path === '/api/plugins/') return route.fulfill(apiData([{ id: plugin, name: 'Training Core', status: 'enabled', desired_status: 'enabled', loaded: true }]))
    if (path === '/api/plugins/components' || path === '/api/plugins/training-core/frontend') return route.fulfill(apiData([meta]))
    if (path.startsWith('/api/plugins/training-core/static/')) {
      const file = resolve(root, decodeURIComponent(path.slice('/api/plugins/training-core/static/'.length)))
      if (!file.startsWith(root + sep)) return route.fulfill({ status: 404 })
      try { return route.fulfill({ status: 200, contentType: 'text/plain', body: await readFile(file, 'utf8') }) }
      catch { return route.fulfill({ status: 404 }) }
    }
    if (path === '/api/plugins/training-core/projects') {
      lists++
      if (confirms && ++backgroundLists >= 2) {
        if (fail) failed = true
        else if (!workspace || allowCompletion) deleted = true
      }
      const state = deletionState()
      const row = state ? { ...project, deletion_state: state, deletion_approval_id: confirmationId,
        deletion_progress: deletionProgress(), ...(failed ? {deletion_reason: failureReason} : {}) } : project
      return route.fulfill(apiData({ list: deleted ? [control] : [row, control], maxPage: 1, currentPage: 1 }))
    }
    if (path === `/api/plugins/training-core/projects/${projectId}/delete-preview` && method === 'GET') return route.fulfill(apiData({
      project_id: projectId, project_name: project.name,
      groups: [
        { key: 'datasets', count: 1, items: [{ id: 'fixture-dataset', name: '待删除的测试数据集' }], remaining: 0 },
        ...(workspace ? [{ key: 'workspaces', count: 1, items: [{ id: 'fixture-workspace', name: '已批准的测试工作区' }], remaining: 0 }] : []),
        { key: 'preserved_repositories', count: 1, items: [{ id: 'fixture-preserved', name: '外部测试仓库' }], remaining: 0 },
      ],
      storage: { logical_bytes: '1024', reserved_bytes: '0', allocated_bytes: '0', observed_physical_bytes: null, physical_release_known: false, workspace_count: workspace ? 1 : 0, scope_confirmed: true },
      blockers: [], preview_token: 'fixture-preview-token', expires_in_seconds: 120,
    }))
    if (path === `/api/plugins/training-core/projects/${projectId}/delete` && method === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ preview_token: 'fixture-preview-token' })
      submissions++
      return route.fulfill(apiData({ deleted: false, state: 'pending_approval', approval_id: confirmationId, workspace_reclamation: workspace }))
    }
    if (path.endsWith('/delete-status')) {
      expect(new URL(route.request().url()).searchParams.get('approval_id')).toBe(confirmationId)
      statusReads++
      return route.fulfill(apiData({ state: deletionState() || 'pending_approval', deleted, approval_id: confirmationId,
        deletion_progress: deletionProgress(true), ...(failed ? { reason: failureReason } : {}) }))
    }
    if (path === '/api/guard/confirmations') {
      const status = failed ? 'failed' : deleted ? 'succeeded' : confirms ? 'dispatched' : 'challenged'
      const result = status === 'failed' ? { message: failureReason } : {}
      return route.fulfill(apiData({ items: [{ id: confirmationId, mode: 'async', can_reissue: status === 'challenged', status, result }], total: 1, page: 1 }))
    }
    if (path === `/api/guard/confirmations/${confirmationId}/reissue-link`) return route.fulfill(apiData({ ticket: 'fixture-ticket', url: '/guard/act/fixture-ticket', expires_in_seconds: 300 }))
    if (path === '/api/guard/act/fixture-ticket' && method === 'GET') return route.fulfill(apiData({
      id: confirmationId, kind_id: 'plugin.training-core.project_delete', summary: '删除训练项目 隔离删除审批测试 及其所属资产',
      risk: 2, strength: 'type_phrase', step_up_required: false, confirmation_phrase: 'DELETE-PROJECT',
      payload_hash: 'c'.repeat(64), preview: null,
    }))
    if (path === '/api/guard/act/fixture-ticket' && method === 'POST') {
      expect(route.request().postDataJSON().phrase).toBe('DELETE-PROJECT')
      confirms++
      return route.fulfill(apiData({ guard_id: confirmationId, kind_id: 'plugin.training-core.project_delete', payload_hash: 'c'.repeat(64), revision: 1, actor_user_id: 9, token: 'fixture-receipt' }))
    }
    return route.fulfill(apiData([]))
  })
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto(pagePath)
  await expect(page.getByText('隔离删除审批测试', { exact: true }).filter({ visible: true })).toBeVisible({ timeout: 60_000 })
  await page.locator(`[data-test="training-project-delete-${projectId}"]`).filter({ visible: true }).click({ timeout: 20000 })
  await expect(page.locator('[data-test="training-project-delete-submit"]')).toBeVisible()
  await expect(page.locator('.training-project-delete-dialog__warning')).toContainText('此操作不可恢复')
  const preview = page.locator('.training-project-delete-dialog__preview')
  await expect(preview).toContainText('外部和跨项目共享资源保留')
  const datasetScope = preview.locator('details').filter({ hasText: '待删除的测试数据集' })
  const protectedScope = preview.locator('details').filter({ hasText: '外部测试仓库' })
  await expect(datasetScope).not.toHaveAttribute('open', '')
  await expect(protectedScope).toHaveAttribute('open', '')
  await expect(protectedScope.getByText('外部测试仓库')).toBeVisible()
  await datasetScope.locator('summary').click()
  await expect(datasetScope).toHaveAttribute('open','')
  await expect(datasetScope.getByText('待删除的测试数据集')).toBeVisible()
  await datasetScope.locator('summary').click()
  await expect(page.locator('[data-test="training-project-delete-submit"]')).toBeEnabled()
  await page.locator('[data-test="training-project-delete-submit"]').click()
  const shell = page.locator('[data-test="guard-card-shell"]')
  await expect(shell).toBeVisible({ timeout: 20_000 })
  expect(new URL(page.url()).pathname).toBe(pagePath)
  while (await shell.locator('[data-test="wizard-next-btn"]').isVisible()) await shell.locator('[data-test="wizard-next-btn"]').click()
  await expect(shell.locator('[data-test="confirm-phrase-input"] input')).toBeVisible()
  await expect(shell.locator('[data-test="guard-confirm-btn"]')).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('guard-inline-project.png') })
  const bounds = await shell.boundingBox()
  expect(bounds!.x).toBeGreaterThanOrEqual(0)
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(1280)
  await shell.locator('[data-test="confirm-phrase-input"] input').fill('DELETE-PROJECT')
  await shell.locator('[data-test="guard-confirm-btn"]').click()
  await expect.poll(() => confirms).toBe(1)
  await expect(shell).toBeHidden({ timeout: 20_000 })
  // A successful self-confirmation does not wait for resource reclamation.
  await expect(page.locator('[data-test="training-project-delete-submit"]')).toBeHidden({ timeout: 20_000 })
  await expect(page.locator(`[data-test="training-project-delete-${controlId}"]`).filter({ visible: true })).toBeEnabled()
  if (fail) {
    const failure = page.getByText('无法删除', { exact: true }).filter({ visible: true })
    await expect(failure).toBeVisible({ timeout: 20_000 })
    await expect(page.locator('.v-chip[title]').filter({ hasText: '无法删除', visible: true })).toHaveAttribute('title', failureReason)
    // The failed execution is durable, but does not prevent a fresh explicit request.
    await page.locator(`[data-test="training-project-delete-${projectId}"]`).filter({ visible: true }).click()
    await expect(page.locator('[data-test="training-project-delete-submit"]')).toBeEnabled()
    await page.locator('[data-test="training-project-delete-cancel"]').click()
    await expect(page.locator('[data-test="training-project-delete-submit"]')).toBeHidden()
  } else {
    if (workspace) {
      const progress = page.locator(`[data-test="training-project-progress-${projectId}"]`).filter({ visible: true })
      await expect(progress).toBeEnabled({ timeout: 12_000 })
      expect(deleted).toBe(false)
      await expect(page.locator(`[data-test="training-project-delete-${projectId}"]`).filter({ visible: true })).toHaveCount(0)
      await progress.click()
      const detail = page.locator('[data-test="project-deletion-progress-dialog"]')
      await expect(detail).toContainText('正在回收工作区及恢复点')
      await expect(detail).toContainText('0/1')
      await expect(detail.locator('details').first()).toContainText('已批准的测试工作区')
      await detail.locator('details').first().locator('summary').click()
      await expect(detail.getByText('结算存储额度')).toBeVisible()
      await detail.getByText('关闭', { exact: true }).click()
      await expect(detail).toBeHidden()
      allowCompletion = true
    }
    await expect(page.getByText('隔离删除审批测试', { exact: true }).filter({ visible: true })).toHaveCount(0, { timeout: 45_000 })
    expect(lists).toBeGreaterThanOrEqual(2)
  }
  expect(statusReads).toBeGreaterThanOrEqual(1)
  expect(backgroundLists).toBeGreaterThanOrEqual(2)
  expect(submissions).toBe(1)
  expect(new URL(page.url()).pathname).toBe(pagePath)
})
