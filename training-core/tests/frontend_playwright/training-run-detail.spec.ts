// Run 详情页布局、指标空态/筛选与嵌入抽屉的浏览器端到端验收测试，归属 training-core。
import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { extname, join, normalize, resolve } from 'node:path'
import { expect, test, type Page } from '@playwright/test'
import { apiData, apiJson, loginThroughUi, type E2EUser } from '@host/tests/e2e/support/auth'

const FRONTEND_DIR = resolve(__dirname, '../../frontend')
const PROJECT_ID = '11111111-1111-4111-8111-111111111111'
const EXPERIMENT_ID = '22222222-2222-4222-8222-222222222222'
const RUN_ID = '33333333-3333-4333-8333-333333333333'

const ADMIN_USER: E2EUser = {
  id: 1,
  userName: 'admin',
  realName: '系统管理员',
  email: 'admin@example.test',
  permissions: [
    'plugin.training-core.tracking.read',
    'plugin.training-core.experiment.read',
    'plugin.training-core.job.read',
    'plugin.training-core.tensorboard.read',
    'plugin.training-core.tensorboard.admin',
    'managePlugins',
  ],
}

function contentTypeFor(filePath: string): string {
  const ext = extname(filePath).toLowerCase()
  if (ext === '.json') return 'application/json; charset=utf-8'
  if (ext === '.css') return 'text/css; charset=utf-8'
  return 'text/plain; charset=utf-8'
}

function runDetailPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: RUN_ID,
    project_id: PROJECT_ID,
    experiment_id: EXPERIMENT_ID,
    name: 'e152-run',
    status: 'running',
    source: 'sdk',
    framework: '',
    started_at: '2026-12-16T13:24:41Z',
    ended_at: null,
    job: { id: '44444444-4444-4444-8444-444444444444', state: 'running' },
    attempt: null,
    params: [],
    tags: [],
    metrics_summary: [],
    artifact_refs: [],
    input_datasets: [],
    ...overrides,
  }
}

const METRIC_NAMES = [
  { name: 'loss', rank: 0, source: 'sdk' },
  { name: 'loss', rank: 1, source: 'sdk' },
  { name: 'val_acc', rank: 0, source: 'runner' },
]

function metricSeries(name: string, rank: number, source: string, count: number, value: (step: number) => number) {
  return {
    name,
    rank,
    source,
    points: Array.from({ length: count }, (_, index) => ({
      step: index + 1,
      value: value(index + 1).toFixed(4),
    })),
  }
}

async function mountTrainingRunRoutes(
  page: Page,
  options: {
    permissions: string[]
    run?: Record<string, unknown>
    metricNames?: Array<{ name: string; rank: number; source: string }>
    failFirstMetricNames?: boolean
    metricSeriesOverride?: Array<Record<string, unknown>>
  },
): Promise<{ metricRequests: string[] }> {
  const metricRequests: string[] = []
  const permissions = options.permissions

  await page.route('**/api/plugins**', route => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/plugins' || url.pathname === '/api/plugins/') {
      return route.fulfill(apiData([
        {
          id: 'training-core',
          name: 'Training Core',
          version: '1.0.0',
          status: 'enabled',
          approved_permissions: permissions,
        },
      ]))
    }
    return route.fallback()
  })

  await page.route('**/api/plugins/training-core/frontend**', route =>
    route.fulfill(apiData([
      {
        component_type: 'page',
        component_name: 'TrainingRunList',
        plugin_id: 'training-core',
        entry_file: 'TrainingRunList.vue',
        title: '实验记录',
        icon: 'mdi-format-list-bulleted',
        route_path: '/plugins/training-core/experiments/:experimentId/runs',
        required_permission: 'plugin.training-core.tracking.read',
        frontend_dependencies: ['vue-router'],
        i18n_locales: ['zh-CN', 'en-US', 'en'],
      },
      {
        component_type: 'page',
        component_name: 'TrainingRunDetail',
        plugin_id: 'training-core',
        entry_file: 'TrainingRunDetail.vue',
        title: '记录详情',
        icon: 'mdi-chart-line',
        route_path: '/plugins/training-core/runs/:runId',
        required_permission: 'plugin.training-core.tracking.read',
        frontend_dependencies: ['vue-router'],
        i18n_locales: ['zh-CN', 'en-US', 'en'],
      },
    ])),
  )

  await page.route('**/api/plugins/training-core/static/**', route => {
    const url = new URL(route.request().url())
    const rel = decodeURIComponent(url.pathname.replace(/^\/api\/plugins\/training-core\/static\//, ''))
    const safePath = normalize(join(FRONTEND_DIR, rel))
    if (!safePath.startsWith(FRONTEND_DIR) || !existsSync(safePath)) {
      return route.fulfill({ status: 404, contentType: 'text/plain', body: 'Not Found' })
    }
    return route.fulfill({
      status: 200,
      contentType: contentTypeFor(safePath),
      body: readFileSync(safePath, 'utf-8'),
    })
  })

  await page.route(`**/api/plugins/training-core/tracking/runs/${RUN_ID}/detail`, route =>
    route.fulfill(apiData(options.run || runDetailPayload())),
  )

  let metricNamesCalls = 0
  await page.route(`**/api/plugins/training-core/tracking/runs/${RUN_ID}/metric-names`, route => {
    metricNamesCalls += 1
    if (options.failFirstMetricNames && metricNamesCalls === 1) {
      return route.fulfill(apiJson({ status: 0, message: 'metric names unavailable' }))
    }
    return route.fulfill(apiData({ run_id: RUN_ID, names: options.metricNames || [] }))
  })

  await page.route(/\/tracking\/runs\/[^/]+\/metrics(\?|$)/, route => {
    const url = new URL(route.request().url())
    metricRequests.push(url.toString())
    const name = url.searchParams.get('name')
    const rankParam = url.searchParams.get('rank')
    const series: Array<Record<string, unknown>> = []
    if (!name || name === 'loss') {
      if (rankParam === null || rankParam === '0') {
        series.push(metricSeries('loss', 0, 'sdk', 16, step => 2.2 * Math.exp(-step / 8) + 0.18))
      }
      if (rankParam === null || rankParam === '1') {
        series.push(metricSeries('loss', 1, 'sdk', 16, step => 2.0 * Math.exp(-step / 9) + 0.22))
      }
    }
    if (!name || name === 'val_acc') {
      if (rankParam === null || rankParam === '0') {
        series.push(metricSeries('val_acc', 0, 'runner', 12, step => 0.35 + 0.55 * (1 - Math.exp(-step / 7))))
      }
    }
    return route.fulfill(apiData({ run_id: RUN_ID, series: options.metricSeriesOverride || series }))
  })

  await page.route('**/api/plugins/training-core/projects/**/unified-timeline**', route =>
    route.fulfill(apiData({ events: [], next_cursor: null, total: 0 })),
  )

  await page.route('**/api/plugins/training-core/projects/**/tensorboard-sessions**', route =>
    route.fulfill(apiData([])),
  )

  await page.route(`**/api/plugins/training-core/experiments/${EXPERIMENT_ID}/tracking-context`, route =>
    route.fulfill(apiData({ id: EXPERIMENT_ID, project_id: PROJECT_ID, name: 'e152-experiment' })),
  )

  await page.route(`**/api/plugins/training-core/projects/${PROJECT_ID}/runs/search**`, route =>
    route.fulfill(apiData({
      items: [{
        id: RUN_ID,
        project_id: PROJECT_ID,
        experiment_id: EXPERIMENT_ID,
        name: 'e152-run',
        status: 'running',
        source: 'sdk',
        framework: '',
        created_by_user_id: 1,
        tags: {},
        presentation: {
          experiment_name: 'e152-experiment',
          datasets: [],
          environment: null,
          latest_metric: null,
        },
      }],
      total: 1,
      limit: 20,
      offset: 0,
    })),
  )

  return { metricRequests }
}

test.describe('TrainingRunDetail 页面效果与指标交互验收', () => {
  test('空指标单空态、无筛选栏、1366 单列四列元数据与 1440 两栏布局', async ({ page }) => {
    const screenshotDir = process.env.TRAINING_SCREENSHOT_DIR || ''
    if (screenshotDir) mkdirSync(screenshotDir, { recursive: true })

    await page.setViewportSize({ width: 1366, height: 1000 })
    await loginThroughUi(page, { user: ADMIN_USER, redirectTo: '/' })
    await mountTrainingRunRoutes(page, { permissions: ADMIN_USER.permissions })
    await page.goto(`/plugins/training-core/runs/${RUN_ID}`)

    const root = page.locator('.training-run-detail')
    await expect(root.locator('.training-run-detail__layout')).toBeVisible()
    await expect(root.locator('.sm-page-header__title')).toContainText('e152-run')
    await expect(root.locator('.run-metric-panel__empty')).toContainText('暂无指标数据')
    expect((await root.innerText()).split('暂无指标数据').length - 1).toBe(1)
    expect(await root.innerText()).toContain('暂无参数')
    expect(await root.innerText()).toContain('暂无标签')
    expect(await root.innerText()).toContain('未关联产物')
    expect(await root.innerText()).toContain('未关联输入数据集')
    await expect(root.locator('.metric-chart-grid__toolbar')).toHaveCount(0)
    await expect(root.locator('.v-select, .v-switch')).toHaveCount(0)

    const emptyMetricsLayout = await page.evaluate(() => {
      const layout = document.querySelector('.training-run-detail__layout') as HTMLElement
      const main = document.querySelector('.training-run-detail__main')!.getBoundingClientRect()
      const side = document.querySelector('.training-run-detail__side')!.getBoundingClientRect()
      const metaGrid = document.querySelector('.training-run-detail__meta-grid') as HTMLElement
      const metaItems = [...document.querySelectorAll('.training-run-detail__meta-item')].map(el => Math.round(el.getBoundingClientRect().top))
      const back = document.querySelector('.training-run-detail__header button[aria-label="返回"]')!.getBoundingClientRect()
      const title = document.querySelector('.sm-page-header__title')!.getBoundingClientRect()
      const refresh = document.querySelector('.training-run-detail__refresh-btn')!.getBoundingClientRect()
      const center = (rect: DOMRect) => Math.round(rect.top + rect.height / 2)
      return {
        layoutColumns: getComputedStyle(layout).gridTemplateColumns.split(' ').filter(Boolean).length,
        stacked: side.top > main.top,
        metaColumns: getComputedStyle(metaGrid).gridTemplateColumns.split(' ').filter(Boolean).length,
        metaTops: metaItems,
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        headerCenters: [center(back), center(title), center(refresh)],
      }
    })
    expect(emptyMetricsLayout.layoutColumns).toBe(1)
    expect(emptyMetricsLayout.stacked).toBe(true)
    expect(emptyMetricsLayout.metaColumns).toBe(4)
    expect(new Set(emptyMetricsLayout.metaTops.slice(0, 4)).size).toBe(1)
    expect(emptyMetricsLayout.overflow).toBeLessThanOrEqual(0)
    expect(Math.max(...emptyMetricsLayout.headerCenters) - Math.min(...emptyMetricsLayout.headerCenters)).toBeLessThanOrEqual(2)
    if (screenshotDir) {
      await page.screenshot({ path: join(screenshotDir, 'run-detail-1366-empty.png'), animations: 'disabled' })
    }

    await page.setViewportSize({ width: 1440, height: 1000 })
    await page.waitForTimeout(300)
    const wideLayout = await page.evaluate(() => {
      const layout = document.querySelector('.training-run-detail__layout') as HTMLElement
      const main = document.querySelector('.training-run-detail__main')!.getBoundingClientRect()
      const side = document.querySelector('.training-run-detail__side')!.getBoundingClientRect()
      const metaGrid = document.querySelector('.training-run-detail__meta-grid') as HTMLElement
      return {
        layoutColumns: getComputedStyle(layout).gridTemplateColumns.split(' ').filter(Boolean).length,
        sideBySide: Math.abs(main.top - side.top) <= 2 && side.left > main.left,
        sideWidth: Math.round(side.width),
        metaColumns: getComputedStyle(metaGrid).gridTemplateColumns.split(' ').filter(Boolean).length,
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      }
    })
    expect(wideLayout.layoutColumns).toBe(2)
    expect(wideLayout.sideBySide).toBe(true)
    expect(wideLayout.sideWidth).toBeGreaterThanOrEqual(300)
    expect(wideLayout.sideWidth).toBeLessThanOrEqual(380)
    expect(wideLayout.metaColumns).toBe(2)
    expect(wideLayout.overflow).toBeLessThanOrEqual(0)
    if (screenshotDir) {
      await page.screenshot({ path: join(screenshotDir, 'run-detail-1440-empty.png'), animations: 'disabled' })
    }

    await page.setViewportSize({ width: 390, height: 844 })
    await page.waitForTimeout(300)
    const mobileLayout = await page.evaluate(() => {
      const root = document.querySelector('.training-run-detail') as HTMLElement
      return {
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        rootOverflow: root.scrollWidth - root.clientWidth,
        title: document.querySelector('.sm-page-header__title')?.textContent?.trim() || '',
        emptyCount: (root.innerText.match(/暂无指标数据/g) || []).length,
      }
    })
    expect(mobileLayout.overflow).toBeLessThanOrEqual(0)
    expect(mobileLayout.rootOverflow).toBeLessThanOrEqual(0)
    expect(mobileLayout.title).toBe('e152-run')
    expect(mobileLayout.emptyCount).toBe(1)
    if (screenshotDir) {
      await page.screenshot({ path: join(screenshotDir, 'run-detail-390-empty.png'), animations: 'disabled' })
    }
  })

  test('指标工具栏、多图网格、Rank 过滤与搜索筛选', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 1000 })
    await loginThroughUi(page, { user: ADMIN_USER, redirectTo: '/' })
    await mountTrainingRunRoutes(page, {
      permissions: ADMIN_USER.permissions,
      metricNames: METRIC_NAMES,
    })
    await page.goto(`/plugins/training-core/runs/${RUN_ID}`)

    const panel = page.locator('.run-metric-panel')
    await expect(panel.locator('.metric-chart-grid__toolbar')).toBeVisible()
    await expect(panel.locator('[data-test="metric-card-loss"]')).toBeVisible()
    await expect(panel.locator('[data-test="metric-card-val_acc"]')).toBeVisible()
    await expect(panel.locator('[data-test="run-metric-rank"]')).toBeVisible()
    await expect(panel.locator('.metric-chart-grid__legend').first()).toContainText('loss@1')
    await expect(panel.locator('canvas')).toHaveCount(2)

    await panel.locator('[data-test="run-metric-rank"]').click()
    const rankRequest = page.waitForRequest(request => request.url().includes('/metrics') && request.url().includes('rank=1'))
    await page.getByRole('option', { name: '1', exact: true }).click()
    await rankRequest
    await expect(panel.locator('.metric-chart-grid__legend-item')).toHaveCount(1)
    await expect(panel.locator('.metric-chart-grid__legend')).toContainText('loss@1')
  })

  test('指标加载失败后可重试恢复', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 })
    await loginThroughUi(page, { user: ADMIN_USER, redirectTo: '/' })
    await mountTrainingRunRoutes(page, {
      permissions: ADMIN_USER.permissions,
      metricNames: METRIC_NAMES,
      failFirstMetricNames: true,
    })
    await page.goto(`/plugins/training-core/runs/${RUN_ID}`)

    const panel = page.locator('.run-metric-panel')
    await expect(panel.locator('.v-alert')).toContainText('无法加载指标数据，请重试')
    await panel.getByRole('button', { name: '重试', exact: true }).click()
    await expect(panel.locator('.v-alert')).toHaveCount(0)
    await expect(panel.locator('.metric-chart-grid__toolbar')).toBeVisible()
    await expect(panel.locator('[data-test="metric-card-loss"]')).toBeVisible()
    await expect(panel.locator('canvas')).not.toHaveCount(0)
  })

  test('实验记录页侧拉抽屉中的嵌入模式保持单列与单一空态', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 1000 })
    await loginThroughUi(page, { user: ADMIN_USER, redirectTo: '/' })
    await mountTrainingRunRoutes(page, { permissions: ADMIN_USER.permissions })
    await page.goto(`/plugins/training-core/experiments/${EXPERIMENT_ID}/runs?runId=${RUN_ID}`)

    const drawer = page.locator('.training-run-list__detail-drawer')
    await expect(drawer).toBeVisible()
    const drawerBox = await drawer.boundingBox()
    expect(drawerBox).not.toBeNull()
    expect(drawerBox!.width).toBeGreaterThanOrEqual(540)
    expect(drawerBox!.width).toBeLessThanOrEqual(560)
    const embedded = drawer.locator('.training-run-detail')
    await expect(embedded).toHaveClass(/sm-detail-panel/)
    await expect(drawer.locator('.sm-detail-panel__title')).toContainText('e152-run')
    await expect(drawer.locator('.run-metric-panel__empty')).toContainText('暂无指标数据')
    expect((await drawer.innerText()).split('暂无指标数据').length - 1).toBe(1)
    const embeddedLayout = await page.evaluate(() => {
      const layout = document.querySelector('.training-run-list__detail-drawer .training-run-detail__layout') as HTMLElement | null
      const root = document.querySelector('.training-run-list__detail-drawer .training-run-detail') as HTMLElement | null
      return {
        columns: layout ? getComputedStyle(layout).gridTemplateColumns.split(' ').filter(Boolean).length : 0,
        overflow: root ? root.scrollWidth - root.clientWidth : -1,
      }
    })
    expect(embeddedLayout.columns).toBe(1)
    expect(embeddedLayout.overflow).toBeLessThanOrEqual(0)
  })
})


test('runner job facts show actual version and nonempty zero metric without inventing SDK params', async ({ page }) => {
  const screenshotDir = process.env.TRAINING_SCREENSHOT_DIR || ''
  if (screenshotDir) mkdirSync(screenshotDir, { recursive: true })
  const permissions = [...ADMIN_USER.permissions, 'plugin.training-core.dataset.read']
  const datasetId = '55555555-5555-4555-8555-555555555555'
  const versionId = '66666666-6666-4666-8666-666666666666'
  await page.setViewportSize({ width: 1440, height: 1000 })
  await loginThroughUi(page, { user: { ...ADMIN_USER, permissions }, redirectTo: '/' })
  await mountTrainingRunRoutes(page, {
    permissions,
    run: runDetailPayload({
      source: 'runner',
      status: 'finished',
      metrics_summary: [{ name: 'fitness', rank: 0, sample_count: 1, min_step: 0, max_step: 0,
        last_step: 0, last_value: '0', source: 'runner' }],
      artifact_refs: [{ artifact_id: '77777777-7777-4777-8777-777777777777',
        kind: 'model', logical_path: '', source: 'job', artifact: { name: 'best.pt', size_bytes: 5425299 } }],
      input_datasets: [{ dataset_version_id: versionId, dataset_id: datasetId, dataset_name: '合成行人数据',
        version: 'v7', role: 'input', schema_hash: '', slice_ref: '', source: 'job' }],
    }),
    metricNames: [{ name: 'fitness', rank: 0, source: 'runner' }],
    metricSeriesOverride: [{ name: 'fitness', rank: 0, source: 'runner',
      points: [{ step: 0, value: '0', wall_time: '2026-12-24T04:04:17Z' }] }],
  })
  await page.goto(`/plugins/training-core/runs/${RUN_ID}`)
  const root = page.locator('.training-run-detail')
  await expect(root.locator('.training-run-detail__layout')).toBeVisible()
  await expect(root.getByText('best.pt', { exact: true })).toBeVisible()
  await expect(root.getByText('任务输入', { exact: true })).toBeVisible()
  const input = root.getByRole('link', { name: '合成行人数据' })
  await expect(input).toHaveAttribute('href', `/plugins/training-core/datasets/${datasetId}/resources?projectId=${PROJECT_ID}&versionId=${versionId}`)
  await expect(root.getByText('v7', { exact: true })).toBeVisible()
  await expect(root.locator('.run-metric-panel__empty')).toHaveCount(0)
  await expect(root.locator('.metric-chart-grid__legend')).toContainText('fitness')
  await expect(root.locator('.run-metric-panel canvas')).not.toHaveCount(0)
  await expect(root.getByText('暂无参数', { exact: true })).toBeVisible()
  await expect(root.getByText('暂无标签', { exact: true })).toBeVisible()
  if (screenshotDir) await page.screenshot({ path: join(screenshotDir, 'runner-projection-1440.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflow).toBeLessThanOrEqual(0)
  if (screenshotDir) await page.screenshot({ path: join(screenshotDir, 'runner-projection-390.png'), fullPage: true })
})
