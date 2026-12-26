// 训练任务详情页头、生命周期进度条与诊断时间线浏览器端到端验收测试，归属 training-core。
import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { extname, join, normalize, resolve } from 'node:path'
import { expect, test, type Page } from '@playwright/test'
import { apiData, apiJson, loginThroughUi, type E2EUser } from '@host/tests/e2e/support/auth'

const FRONTEND_DIR = resolve(__dirname, '../../frontend')
const PROJECT_ID = '11111111-1111-4111-8111-111111111111'
const EXPERIMENT_ID = '22222222-2222-4222-8222-222222222222'
const JOB_ID = '33333333-3333-4333-8333-333333333333'

const ADMIN_USER: E2EUser = {
  id: 1,
  userName: 'admin',
  realName: '系统管理员',
  email: 'admin@example.test',
  permissions: [
    'plugin.training-core.job.read',
    'plugin.training-core.job.submit',
    'plugin.training-core.job.cancel',
    'plugin.training-core.artifact.read',
    'plugin.training-core.artifact.write',
    'plugin.training-core.artifact.delete',
    'plugin.training-core.model.read',
    'plugin.training-core.project.admin',
    'managePlugins',
  ],
}

const VIEWER_USER: E2EUser = {
  id: 2,
  userName: 'viewer',
  realName: '项目观察员',
  email: 'viewer@example.test',
  permissions: [
    'plugin.training-core.job.read',
    'plugin.training-core.artifact.read',
    'plugin.training-core.model.read',
  ],
}

function contentTypeFor(filePath: string): string {
  const ext = extname(filePath).toLowerCase()
  if (ext === '.json') return 'application/json; charset=utf-8'
  if (ext === '.css') return 'text/css; charset=utf-8'
  return 'text/plain; charset=utf-8'
}

async function mountTrainingJobDetailRoutes(page: Page, permissions: string[], jobOverride?: () => Record<string, unknown>): Promise<void> {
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
        component_name: 'TrainingJobDetail',
        plugin_id: 'training-core',
        entry_file: 'TrainingJobDetail.vue',
        title: '训练任务详情',
        icon: 'mdi-console-line',
        route_path: '/plugins/training-core/jobs/:jobId',
        required_permission: 'plugin.training-core.job.read',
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

  await page.route(`**/api/plugins/training-core/projects/${PROJECT_ID}**`, route => {
    const url = new URL(route.request().url())
    if (url.pathname.endsWith('/unified-timeline')) {
      return route.fulfill(apiData({
        events: [
          {
            id: 'ev-1',
            run_id: null,
            job_id: JOB_ID,
            project_id: PROJECT_ID,
            experiment_id: EXPERIMENT_ID,
            source: 'scheduler',
            event_type: 'training.observed.scheduler.gpu.allocated',
            label: 'training.observed.scheduler.gpu.allocated',
            status: 'info',
            step: null,
            node_uuid: 'node-alpha-uuid',
            rank: 0,
            wall_time: '2026-11-24T01:54:02Z',
            actor: 'service-scheduler',
            summary: '',
            payload: {},
            created_at: '2026-11-24T01:54:02Z',
          },
          {
            id: 'ev-2',
            run_id: null,
            job_id: JOB_ID,
            project_id: PROJECT_ID,
            experiment_id: EXPERIMENT_ID,
            source: 'runner',
            event_type: 'training.observed.runner.exec.state_changed',
            label: '运行环境状态更新：失败',
            status: 'error',
            step: 12,
            node_uuid: 'node-alpha-uuid',
            rank: 0,
            wall_time: '2026-11-24T01:54:05Z',
            actor: 'compute-runner-env',
            summary: 'RuntimeError: DataLoader worker exited unexpectedly',
            payload: {},
            created_at: '2026-11-24T01:54:05Z',
          },
        ],
        next_cursor: null,
        total: 2,
      }))
    }
    return route.fulfill(apiData({ id: PROJECT_ID, name: 'yolo-e2e' }))
  })

  await page.route(`**/api/plugins/training-core/experiments/${EXPERIMENT_ID}**`, route =>
    route.fulfill(apiData({ id: EXPERIMENT_ID, project_id: PROJECT_ID, name: 'yolo-e2e-exp1' })),
  )

  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/artifacts**`, route =>
    route.fulfill(apiData({ list: [{ id: 'art-1', name: 'config-resolved.yaml', artifact_type: 'other', size_bytes: 1024, sha256: 'a'.repeat(64), object_key: 'jobs/config.yaml', source: 'runner' }], total: 1 })),
  )

  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/checkpoints**`, route =>
    route.fulfill(apiData({ list: [], total: 0 })),
  )

  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/model-versions**`, route =>
    route.fulfill(apiData({ list: [], total: 0 })),
  )

  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/logs**`, route =>
    route.fulfill(apiData({
      items: [
        { seq: 1, stream: 'stderr', text: 'Traceback (most recent call last):\n  File "train.py", line 42, in <module>\nRuntimeError: dataset config invalid\n' },
      ],
      next_after_seq: 1,
    })),
  )

  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/timeline**`, route =>
    route.fulfill(apiData({
      job_id: JOB_ID,
      project_id: PROJECT_ID,
      state: 'failed',
      timeline: [
        { phase: 'submit', label: '任务提交', status: 'completed', started_at: '2026-11-24T01:54:00Z', ended_at: '2026-11-24T01:54:00Z', duration_seconds: 0, actor: 'admin', error_code: '', error_summary: '', event_type: '' },
        { phase: 'training.job.submitted', label: '任务提交', status: 'completed', started_at: '2026-11-24T01:54:00Z', ended_at: '2026-11-24T01:54:00Z', duration_seconds: 0, actor: 'platform-core', error_code: '', error_summary: '', event_type: 'training.job.submitted' },
        { phase: 'queue', label: '入队/等待', status: 'completed', started_at: '2026-11-24T01:54:00Z', ended_at: '2026-11-24T01:54:04Z', duration_seconds: 4, actor: '', error_code: '', error_summary: '', event_type: '' },
        { phase: 'training.observed.scheduler.gpu.allocated', label: '分配计算资源', status: 'completed', started_at: '2026-11-24T01:54:02Z', ended_at: '2026-11-24T01:54:02Z', duration_seconds: 0, actor: 'service-scheduler', error_code: '', error_summary: '', event_type: 'training.observed.scheduler.gpu.allocated' },
        { phase: 'training.observed.scheduler.job.dispatched', label: '派发至节点', status: 'completed', started_at: '2026-11-24T01:54:03Z', ended_at: '2026-11-24T01:54:03Z', duration_seconds: 0, actor: 'service-scheduler', error_code: '', error_summary: '', event_type: 'training.observed.scheduler.job.dispatched' },
        { phase: 'run', label: '训练运行', status: 'error', started_at: '2026-11-24T01:54:04Z', ended_at: '2026-11-24T01:54:05Z', duration_seconds: 1, actor: 'compute-runner-env', error_code: 'exit_code', error_summary: 'exit_code=1', event_type: '' },
        { phase: 'settle', label: '资源核算', status: 'completed', started_at: '2026-11-24T01:54:05Z', ended_at: '2026-11-24T01:54:05Z', duration_seconds: 0, actor: '', error_code: '', error_summary: '', event_type: '' },
        { phase: 'log', label: 'INFO 日志分片 #1', status: 'completed', started_at: '2026-11-24T01:54:05Z', ended_at: '2026-11-24T01:54:05Z', duration_seconds: 0, actor: '', error_code: '', error_summary: 'object_key=logs/3333/0001.log bytes=128 lines=4', event_type: 'runner.exec.log_chunk' },
      ],
      diagnostics: [
        {
          id: 'diag-1',
          code: 'nonzero_exit',
          title: '进程非零退出',
          severity: 'error',
          summary: '任务以 exit_code=1 结束',
          suggestion: '查看 stderr/stdout 日志、入口命令和依赖安装输出后再重试。',
          requires_approval: false,
          resolved_at: null,
        },
      ],
      observability: {
        outbox_event_count: 3,
        log_chunk_count: 1,
        has_runner_exec_handle: true,
        assigned_node_uuids: ['node-alpha-uuid'],
      },
    })),
  )

  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}`, route => {
    if (route.request().method() === 'GET') {
      return route.fulfill(apiJson({
        status: 1,
        data: {
          id: JOB_ID,
          project_id: PROJECT_ID,
          experiment_id: EXPERIMENT_ID,
          submitted_by_user_id: 1,
          submitted_by: { id: 1, username: 'admin', display_name: 'admin' },
          submitted_via: 'human',
          state: 'failed',
          entrypoint: 'python train.py',
          gpu_request: { kind: 'gpu', vendor: 'NVIDIA', architecture: 'RTX 4090', memory_gb: 24, count: 1 },
          priority: 0,
          estimated_gpu_hours: '2.00',
          actual_gpu_hours: '0.01',
          max_runtime_seconds: 3600,
          env_preset_version_id: 'env-1',
          env_preset_version_label: 'PyTorch 2.4 CUDA 12.4 · v1',
          code_snapshot_id: 'snap-1',
          code_snapshot_label: 'Ready 快照 · main · a1b2c3d4e5f60718',
          assigned_node_uuids: ['node-alpha-uuid'],
          assigned_nodes: [{ uuid: 'node-alpha-uuid', name: 'gpu-worker-01', online: true }],
          runner_exec_handle: 'handle-1',
          submitted_at: '2026-11-24T01:54:00Z',
          started_at: '2026-11-24T01:54:04Z',
          finished_at: '2026-11-24T01:54:05Z',
          exit_code: 1,
          ...(jobOverride?.() || {}),
        },
      }))
    }
    return route.fallback()
  })
}

test.describe('TrainingJobDetail 诊断与详情体验验收', () => {
  test('管理员在桌面端、深色模式与移动端下展示人话诊断、对齐操作栏且无竖排折行或横向溢出', async ({ page }) => {
    const screenshotDir = process.env.TRAINING_SCREENSHOT_DIR || ''
    if (screenshotDir) mkdirSync(screenshotDir, { recursive: true })

    await page.setViewportSize({ width: 1440, height: 1180 })
    const targetUrl = `/plugins/training-core/jobs/${JOB_ID}?tab=timeline`
    await loginThroughUi(page, { user: ADMIN_USER, redirectTo: '/' })
    await mountTrainingJobDetailRoutes(page, ADMIN_USER.permissions)
    await page.goto(targetUrl)

    await expect(page.locator('.job-detail-header h1')).toContainText('train')
    await expect(page.locator('.training-job-detail__diagnostic-heading')).toContainText('训练进程异常退出')

    // 1. 验证顶栏「重试」在「更多操作」左侧且垂直居中对齐
    const retryBtn = page.getByRole('button', { name: '重试', exact: true })
    const moreBtn = page.getByRole('button', { name: '更多操作', exact: true })
    await expect(retryBtn).toBeVisible()
    await expect(moreBtn).toBeVisible()
    const retryBox = await retryBtn.boundingBox()
    const moreBox = await moreBtn.boundingBox()
    expect(retryBox).not.toBeNull()
    expect(moreBox).not.toBeNull()
    expect(retryBox!.x).toBeLessThan(moreBox!.x)
    const retryCenterY = retryBox!.y + retryBox!.height / 2
    const moreCenterY = moreBox!.y + moreBox!.height / 2
    expect(Math.abs(retryCenterY - moreCenterY)).toBeLessThanOrEqual(2)

    // 2. 验证生命周期步骤条：失败任务不在未到达的「完成」步骤下展示结束时间
    const lifecycleSegments = page.locator('.training-job-lifecycle__segment')
    await expect(lifecycleSegments).toHaveCount(5)
    await expect(lifecycleSegments.nth(4).locator('.training-job-lifecycle__detail')).toHaveCount(0)

    // 3. 验证不讲人话的内部标识与日志分片存储路径全部消除
    const bodyText = await page.locator('.training-job-detail').innerText()
    expect(bodyText).not.toContain('nonzero_exit')
    expect(bodyText).not.toContain('进程非零退出')
    expect(bodyText).not.toContain('exit_code=1')
    expect(bodyText).not.toContain('入队/等待')
    expect(bodyText).not.toContain('object_key=')
    expect(bodyText).not.toContain('日志分片 #1')
    expect(bodyText).not.toContain('service-scheduler')
    expect(bodyText).not.toContain('compute-runner-env')
    expect(bodyText).not.toContain('training.observed.scheduler.gpu.allocated')
    expect(bodyText).toContain('已启动执行')
    expect(bodyText).toContain('gpu-worker-01')
    expect(bodyText).toContain('排队等待')
    expect(bodyText).toContain('资源调度器')
    expect(bodyText).toContain('退出码 1')

    // 4. 验证阶段记录表「耗时」列单行不折行（不会把「4 秒」挤成两行竖排）
    const durationCell = page.locator('.training-job-detail__results-table--timeline tbody tr').nth(1).locator('td').nth(4)
    await expect(durationCell).toHaveText('4 秒')
    await expect(durationCell).toHaveCSS('white-space', 'nowrap')
    const durationBox = await durationCell.boundingBox()
    expect(durationBox).not.toBeNull()
    expect(durationBox!.height).toBeLessThanOrEqual(54)

    // 5. 验证无横向溢出并保存桌面浅色截图
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    if (screenshotDir) {
      await page.evaluate(() => window.scrollTo(0, 0))
      await page.screenshot({ path: join(screenshotDir, 'job-detail-desktop-light.png'), animations: 'disabled' })
    }

    // 6. 验证「更多操作」菜单与「克隆训练任务」弹窗文案与键盘关闭
    await moreBtn.click()
    const cloneItem = page.getByRole('menuitem', { name: '克隆' })
    await expect(cloneItem).toBeVisible()
    await cloneItem.click()
    const dialog = page.getByRole('dialog')
    await expect(dialog).toContainText('克隆训练任务')
    await expect(dialog).toContainText('最大运行时长（秒）')
    await expect(dialog).not.toContainText('最大秒数')
    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()

    // 7. 验证诊断卡片「查看日志」快捷跳转与返回
    await page.locator('.training-job-detail__diagnostic-card').getByRole('button', { name: '查看日志' }).click()
    await expect(page).toHaveURL(/tab=logs/)
    await page.getByRole('tab', { name: /诊断/ }).click()
    await expect(page).toHaveURL(/tab=timeline/)

    // 8. 验证深色模式切换与截图
    const darkToggle = page.locator('header button, .v-app-bar button').filter({ has: page.locator('.mdi-weather-night, .mdi-brightness-4, .mdi-white-balance-sunny, .mdi-theme-light-dark') }).first()
    await expect(darkToggle).toBeVisible()
    await darkToggle.click()
    await expect(page.locator('.v-theme--dark').first()).toBeVisible()
    if (screenshotDir) {
      await page.evaluate(() => window.scrollTo(0, 0))
      await page.screenshot({ path: join(screenshotDir, 'job-detail-desktop-dark.png'), animations: 'disabled' })
    }

    // 9. 验证移动端 390px 布局无横向溢出与挤压（按真实手机首屏加载，侧边栏默认收起）
    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto(targetUrl)
    await expect(page.locator('.training-job-detail__diagnostic-heading')).toBeVisible()
    const mobileOverflow = await page.evaluate(() => {
      const vw = window.innerWidth
      const root = document.querySelector('.training-job-detail') as HTMLElement | null
      const culprits = Array.from(document.querySelectorAll('*'))
        .filter(el => !el.closest('.v-slide-group__container, .v-table__wrapper, .training-job-detail__table-frame'))
        .map(el => ({
          tag: el.tagName.toLowerCase(),
          cls: typeof el.className === 'string' ? el.className.slice(0, 80) : '',
          right: Math.round(el.getBoundingClientRect().right),
        }))
        .filter(item => item.right > vw + 1)
        .slice(0, 10)
      return {
        scrollWidth: document.documentElement.scrollWidth,
        detailScrollWidth: root?.scrollWidth ?? 0,
        detailClientWidth: root?.clientWidth ?? 0,
        vw,
        culprits,
      }
    })
    expect(mobileOverflow.scrollWidth, JSON.stringify(mobileOverflow)).toBeLessThanOrEqual(mobileOverflow.vw)
    if (screenshotDir) {
      await page.evaluate(() => window.scrollTo(0, 0))
      await page.screenshot({ path: join(screenshotDir, 'job-detail-mobile.png'), animations: 'disabled' })
    }
  })

  test('只读成员可查看可读诊断与阶段记录，且不暴露管理员或写操作按钮', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 860 })
    await loginThroughUi(page, { user: VIEWER_USER, redirectTo: '/' })
    await mountTrainingJobDetailRoutes(page, VIEWER_USER.permissions)
    await page.goto(`/plugins/training-core/jobs/${JOB_ID}?tab=timeline`)

    await expect(page.locator('.training-job-detail__diagnostic-heading')).toContainText('训练进程异常退出')
    await expect(page.getByRole('button', { name: '重试', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: '更多操作', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: '标记已处理', exact: true })).toHaveCount(0)
    // 只读成员依然可以使用「查看日志」排查问题
    await expect(page.locator('.training-job-detail__diagnostic-card').getByRole('button', { name: '查看日志' })).toBeVisible()
  })
})

test('可信退出进入收尾且自然刷新到终态，关闭重复停止并冻结真实时长', async ({ page }) => {
  let phase = 'running'
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.setViewportSize({ width: 1440, height: 1000 })
  await loginThroughUi(page, { user: ADMIN_USER, redirectTo: '/' })
  await mountTrainingJobDetailRoutes(page, ADMIN_USER.permissions, () => ({
    state: phase === 'completed' ? 'completed' : 'running',
    execution_phase: phase, execution_stage: phase === 'completed' ? 'completed' : 'running',
    actual_started_at: '2026-11-24T01:54:04Z',
    actual_finished_at: phase === 'running' ? null : '2026-11-24T01:55:44Z',
    compute_released: phase !== 'running', finished_at: phase === 'completed' ? '2026-11-24T01:55:44Z' : null,
    actual_gpu_hours: phase === 'completed' ? '0.027778' : null, exit_code: phase === 'completed' ? 0 : null,
  }))
  await page.goto(`/plugins/training-core/jobs/${JOB_ID}?tab=overview`)
  const header = page.locator('.job-detail-header')
  await expect(header.locator('.v-chip')).toContainText('运行中')
  await expect(header.getByRole('button', { name: '停止任务', exact: true })).toBeVisible()
  phase = 'finalizing'
  await expect(header.locator('.v-chip')).toContainText('收尾中', { timeout: 18_000 })
  await expect(header.getByRole('button', { name: '停止任务', exact: true })).toHaveCount(0)
  const duration = header.locator('.job-detail-header__meta-value').last()
  await expect(duration).toContainText('1 分 40 秒')
  await expect(page.locator('.training-job-lifecycle__segment').nth(4)).toContainText('收尾中')
  await expect(page.locator('.training-job-lifecycle__segment').nth(4).locator('.training-job-lifecycle__marker--completed')).toHaveCount(0)
  await page.setViewportSize({ width: 390, height: 844 })
  await expect.poll(async () => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await expect(duration).toContainText('1 分 40 秒')
  const screenshotDir = process.env.TRAINING_SCREENSHOT_DIR
  if (screenshotDir) await page.screenshot({ path: join(screenshotDir, 'job-finalizing-real-browser-fixture.png') })
  phase = 'completed'
  await expect(header.locator('.v-chip')).toContainText('已完成', { timeout: 18_000 })
  await expect(duration).toContainText('1 分 40 秒')
  await expect(page.locator('.training-job-lifecycle__segment').nth(4).locator('.training-job-lifecycle__marker--completed')).toHaveCount(1)
  expect(errors).toEqual([])
})

test('真实浏览器显示暂停产物、失败可重试及人工放弃确认取消不提交', async ({ page }) => {
  const errors: string[]=[]
  page.on('pageerror', error=>errors.push(error.message))
  await page.setViewportSize({width:1440,height:1000})
  const actor = {...ADMIN_USER, permissions:[...ADMIN_USER.permissions,'plugin.training-core.job.delete']}
  await loginThroughUi(page,{user:actor,redirectTo:'/'})
  await mountTrainingJobDetailRoutes(page,actor.permissions,()=>({
    state:'running',execution_phase:'finalizing',compute_released:true,
    artifact_collection_paused:true,artifact_collection_recoverable:true,
  }))
  let retries=0,discarded=0
  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/artifacts/retry`,route=>{
    retries++;return route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({status:0,message:'fixture upload still unavailable'})})
  })
  await page.route(`**/api/plugins/training-core/jobs/${JOB_ID}/artifacts/discard`,route=>{
    discarded++;return route.fulfill(apiData({state:'pending',approval_id:'fixture-only'}))
  })
  await page.goto(`/plugins/training-core/jobs/${JOB_ID}?tab=overview`)
  const card=page.locator('[data-test="job-artifact-publication-paused"]')
  await expect(card).toBeVisible()
  const retry=card.getByRole('button',{name:'重新收集'})
  const discard=card.getByRole('button',{name:'放弃未上传产物'})
  await expect(retry).toBeVisible()
  await expect(discard).toBeVisible()
  await retry.click()
  await expect.poll(()=>retries).toBe(1)
  await expect(retry).toBeVisible()
  await discard.click()
  await expect(page.getByText('通过安全审批后，永久放弃未完成上传的产物并删除节点原文件，不可撤销。')).toBeVisible()
  await page.getByRole('button',{name:'取消',exact:true}).last().click()
  expect(discarded).toBe(0)
  await page.setViewportSize({width:390,height:844})
  await expect.poll(async()=>page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await expect(card).toBeVisible()
  expect(errors).toEqual([])
  const screenshotDir=process.env.TRAINING_SCREENSHOT_DIR
  if(screenshotDir) await page.screenshot({path:join(screenshotDir,'artifact-paused-real-browser-fixture.png')})
})
