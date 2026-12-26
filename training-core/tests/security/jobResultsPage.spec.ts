import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingJobDetail from '../../frontend/TrainingJobDetail.vue'
import zhCN from '../../frontend/i18n/zh-CN.json'

const passthrough = { template: '<div><slot /><slot name="append" /></div>' }
const stubs = Object.fromEntries([
  'VContainer', 'VProgressLinear', 'VSkeletonLoader', 'VIcon', 'VChip', 'VTab', 'VWindow', 'VWindowItem',
  'VCard', 'VCardTitle', 'VDivider', 'VCardText', 'VTable', 'VRow', 'VCol', 'VDialog',
  'VCardActions', 'VSpacer', 'VTextField', 'VSelect',
].map(name => [name, passthrough]))

async function mountPage(
  artifactRead: () => Promise<unknown>,
  canReadResults = true,
  checkpointRead: () => Promise<unknown> = async () => ({ status: 1, data: { list: [] } }),
  timelineRead: () => Promise<unknown> = async () => ({ status: 1, data: { timeline: [], diagnostics: [] } }),
  jobState = 'failed',
  actionHost: { post?: (url: string, body: unknown) => Promise<unknown>; confirm?: () => Promise<boolean>; permissions?: string[]; child?: Record<string, unknown> } = {},
) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) }],
  })
  await router.push('/plugins/training-core/jobs/job-1?tab=artifacts&keep=value#results')
  await router.isReady()
  const get = vi.fn(async (url: string) => {
    if (actionHost.child && url.endsWith(`/jobs/${actionHost.child.id}`)) return { status: 1, data: actionHost.child }
    if (url.endsWith('/artifacts')) return artifactRead()
    if (url.endsWith('/checkpoints')) return checkpointRead()
    if (url.endsWith('/model-versions')) return { status: 1, data: { list: [] } }
    if (url.endsWith('/timeline')) return timelineRead()
    if (/\/jobs\/job-[12]$/.test(url)) return { status: 1, data: {
      id: url.endsWith('job-1') ? 'job-1' : 'job-2', project_id: 'project-1', experiment_id: 'experiment-1',
      submitted_by_user_id: 1, state: jobState, entrypoint: 'train.py',
      gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
      priority: 0, max_runtime_seconds: 3600,
    } }
    return { status: 1, data: { id: 'context', name: 'Context' } }
  })
  const wrapper = mount(TrainingJobDetail, {
    global: {
      plugins: [router],
      provide: {
        pluginSDK: { i18n: (key: string) => {
          const value = key.split('.').reduce<unknown>((value, segment) => (
            value && typeof value === 'object' ? (value as Record<string, unknown>)[segment] : undefined
          ), zhCN)
          return typeof value === 'string' ? value : key
        } },
        httpClient: { get, post: actionHost.post },
        pluginFrontendHost: {
          notify: vi.fn(),
          confirm: actionHost.confirm,
          hasPermission: (permission: string) => permission === 'plugin.training-core.job.read' || canReadResults && ['plugin.training-core.artifact.read', 'plugin.training-core.model.read', ...(actionHost.permissions || [])].includes(permission),
        },
      },
      stubs: {
        ...stubs,
        VForm: { template: '<form><slot /></form>' },
        VAlert: { props: ['text'], template: '<aside class="alert"><slot name="title" />{{ text }}<slot /><slot name="append" /></aside>' },
        VBtn: { props: ['loading'], template: '<button :disabled="loading"><slot /></button>' },
        VTabs: { name: 'VTabs', props: ['modelValue'], emits: ['update:modelValue'], template: '<nav><slot /></nav>' },
        JobDetailHeader: true, JobLifecycleRail: true, JobStateBadge: true,
        LogTail: true, UserIdentity: true, UnifiedTimelinePanel: true,
        RunMetricPanel: true,
        // 资源 Tab 内的图表组件依赖 Vuetify 的 v-btn-toggle，本 spec 只验证结果页状态，
        // 因此整体打桩，避免图表容器在无 Vuetify 环境下中断整页渲染。
        JobResourceCharts: true,
      },
    },
  })
  await flushPromises()
  return { wrapper, router, get }
}

describe('job result page states', () => {
  it('groups overview details below full-width tabs without embedding a log preview', async () => {
    const { wrapper } = await mountPage(async () => ({ status: 1, data: { list: [] } }))
    wrapper.findComponent({ name: 'VTabs' }).vm.$emit('update:modelValue', 'overview')
    await flushPromises()
    // 概览不再内嵌日志：日志只在「日志」页签展示，避免同一内容两处渲染。
    expect(wrapper.find('.training-job-detail__log-preview').exists()).toBe(false)
    const side = wrapper.get('.training-job-detail__overview-side')
    expect(side.text()).toContain(zhCN.training_core.jobDetail.cards.execution)
    expect(side.text()).not.toContain(zhCN.training_core.jobDetail.resources.project)
    expect(side.text()).not.toContain(zhCN.training_core.jobDetail.resources.gpu)
    expect(side.text()).not.toContain(zhCN.training_core.jobDetail.resources.priority)
    expect(side.findAll('.training-job-detail__surface-card')).toHaveLength(1)
    expect(side.find('.training-job-detail__usage-card').exists()).toBe(true)
    expect(wrapper.find('.training-job-detail__tabs--overview').exists()).toBe(false)
    wrapper.unmount()
  })

  it('omits redundant overview events and explanatory copy while retaining diagnostics', async () => {
    const { wrapper } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, undefined, 'cancelled')
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.cards.recentEvents)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.resources.exitReason)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.exit.cancelled)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.unifiedHelp)
    expect(wrapper.findComponent({ name: 'JobLifecycleRail' }).exists()).toBe(true)
    expect(wrapper.findComponent({ name: 'UnifiedTimelinePanel' }).exists()).toBe(true)
    expect(wrapper.find('.training-job-detail__usage-card').text()).toContain(zhCN.training_core.jobDetail.resources.exitCode)
    wrapper.unmount()
  })

  it.each([401, 403, 404])('结果访问错误有明确文案，不冒充成功空态 %s', async status => {
    const { wrapper } = await mountPage(async () => { throw { response: { status } } })
    const message = status === 404 ? zhCN.training_core.jobDetail.results.notFound : zhCN.training_core.jobDetail.results.accessDenied
    expect(wrapper.text()).toContain(message)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.artifacts.empty)
    wrapper.unmount()
  })

  it('wires stop confirmation without allowing an unconfirmed request', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { id: 'job-1', project_id: 'project-1', experiment_id: 'experiment-1', state: 'cancelled' } })
    const { wrapper, get } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, undefined, 'running', {
      post, permissions: ['plugin.training-core.job.cancel'],
    })
    const confirm = () => wrapper.findAll('button').find(button => button.text() === '确认停止')!
    await confirm().trigger('click')
    await flushPromises()
    const businessCalls = () => post.mock.calls.filter(([url]) => !url.endsWith('/telemetry-stream-ticket'))
    expect(businessCalls()).toHaveLength(0)
    wrapper.findComponent({ name: 'JobDetailHeader' }).vm.$emit('stop')
    await flushPromises()
    await confirm().trigger('click')
    await flushPromises()
    expect(businessCalls()).toHaveLength(1)
    expect(businessCalls()[0]?.[0]).toContain('/jobs/job-1/cancel')
    expect(get.mock.calls.filter(([url]) => url.endsWith('/jobs/job-1'))).toHaveLength(2)
    wrapper.unmount()
  })

  it('submits the clone form and verifies the new job before navigation', async () => {
    const id = '44444444-4444-4444-8444-444444444444'
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: id, state: 'queued' } })
    const { wrapper, router } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, undefined, 'failed', {
      post, permissions: ['plugin.training-core.job.submit'], child: {
        id, project_id: 'project-1', experiment_id: 'experiment-1', state: 'queued',
        derived_from_job_id: 'job-1', lineage_kind: 'clone',
      },
    })
    wrapper.findComponent({ name: 'JobDetailHeader' }).vm.$emit('clone')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const businessCalls = post.mock.calls.filter(([url]) => !url.endsWith('/telemetry-stream-ticket'))
    expect(businessCalls).toHaveLength(1)
    expect(businessCalls[0]?.[0]).toContain('/jobs/job-1/clone')
    expect(businessCalls[0]?.[1].entrypoint).toBe('train.py')
    expect(router.currentRoute.value.params.jobId).toBe(id)
    wrapper.unmount()
  })

  it('wires artifact deletion through confirmation and refreshes the list only after success', async () => {
    const artifact = { id: 'artifact-1', job_id: 'job-1', project_id: 'project-1', name: 'Model.pt', artifact_type: 'model', object_key: 'models/model.pt' }
    const read = vi.fn().mockResolvedValueOnce({ status: 1, data: { list: [artifact] } })
      .mockResolvedValue({ status: 1, data: { list: [] } })
    const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    const post = vi.fn().mockResolvedValue({ status: 1, data: { ...artifact, deleted: true } })
    const { wrapper } = await mountPage(read, true, undefined, undefined, 'failed', {
      post, confirm, permissions: ['plugin.training-core.artifact.delete'],
    })
    await wrapper.get('button[title="删除"]').trigger('click')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Model.pt')
    await wrapper.get('button[title="删除"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(post).toHaveBeenCalledTimes(1)
    expect(read).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).not.toContain('Model.pt')
    expect(wrapper.text()).toContain('暂无产出物')
    wrapper.unmount()
  })

  it('wires checkpoint marking through the scoped result action', async () => {
    const checkpoint = { id: 'checkpoint-1', step: 7, artifact: { id: 'artifact-1', object_key: 'checkpoints/step-7.pt' } }
    const post = vi.fn().mockResolvedValue({ status: 1, data: { ...checkpoint, job_id: 'job-1', project_id: 'project-1', is_best: true } })
    const readCheckpoints = vi.fn().mockResolvedValue({ status: 1, data: { list: [checkpoint] } })
    const { wrapper } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, readCheckpoints, undefined, 'failed', {
      post, permissions: ['plugin.training-core.artifact.write'],
    })
    await wrapper.get(`button[title="${zhCN.training_core.jobDetail.actions.markBest}"]`).trigger('click')
    await flushPromises()
    expect(post.mock.calls[0]?.[0]).toContain('/checkpoints/checkpoint-1/mark-best')
    expect(readCheckpoints).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('deduplicates retry clicks while a timeline request is pending', async () => {
    let finish: (value: unknown) => void = () => undefined
    const timelineRead = vi.fn().mockRejectedValueOnce(new Error('unavailable'))
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const { wrapper } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, timelineRead)
    const errors = wrapper.findAll('.alert').filter(alert => alert.text().includes(zhCN.training_core.jobDetail.timeline.loadFailed))
    expect(errors).toHaveLength(1)
    await errors[0]!.find('button').trigger('click')
    await errors[0]!.find('button').trigger('click')
    expect(timelineRead).toHaveBeenCalledTimes(2)
    finish({ status: 1, data: { timeline: [], diagnostics: [] } })
    await flushPromises()
    wrapper.unmount()
  })

  it('does not publish a late timeline from the previous job after navigation', async () => {
    let finish: (value: unknown) => void = () => undefined
    const timelineRead = vi.fn()
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce({ status: 1, data: { timeline: [], diagnostics: [] } })
    const { wrapper, router, get } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, timelineRead)
    await router.push('/plugins/training-core/jobs/job-2?tab=timeline')
    await flushPromises()
    finish({ status: 1, data: {
      timeline: [{ label: 'Stale event', status: 'failed' }],
      diagnostics: [{ code: 'old', title: 'Old diagnosis', summary: 'Old job secret', severity: 'error' }],
    } })
    await flushPromises()
    expect(wrapper.text()).not.toContain('Old job secret')
    expect(get.mock.calls.some(([url]) => url.endsWith('/jobs/job-2'))).toBe(true)
    wrapper.unmount()
  })

  it('does not claim an empty timeline or healthy diagnosis while its read is loading or failed', async () => {
    let finish: (value: unknown) => void = () => undefined
    const timelineRead = vi.fn()
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockRejectedValueOnce(new Error('unavailable'))
      .mockResolvedValueOnce({ status: 1, data: { timeline: [], diagnostics: [] } })
    const { wrapper } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, timelineRead)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.empty)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.noDiagnostics)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.runnerUnbound)
    finish({ status: 1, data: null })
    await flushPromises()
    const error = () => wrapper.findAll('.alert').find(alert => alert.text().includes(zhCN.training_core.jobDetail.timeline.loadFailed))
    expect(error()).toBeDefined()
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.empty)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.noDiagnostics)
    await error()!.find('button').trigger('click')
    await flushPromises()
    expect(error()).toBeDefined()
    await error()!.find('button').trigger('click')
    await flushPromises()
    expect(error()).toBeUndefined()
    expect(wrapper.text()).toContain(zhCN.training_core.jobDetail.timeline.empty)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.noDiagnostics)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.runnerUnbound)
    expect(timelineRead).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })

  it('keeps the last known timeline and diagnosis alongside a refresh error', async () => {
    const timelineRead = vi.fn().mockResolvedValueOnce({ status: 1, data: {
      timeline: [{ phase: 'running', label: 'Running', status: 'failed' }],
      diagnostics: [{ code: 'cleanup_failed', title: 'Cleanup failed', severity: 'error', summary: 'Cleanup pending' }],
      observability: { outbox_event_count: 0, log_chunk_count: 0, has_runner_exec_handle: false },
    } }).mockRejectedValue(new Error('unavailable'))
    const { wrapper, get } = await mountPage(async () => ({ status: 1, data: { list: [] } }), true, undefined, timelineRead, 'running')
    expect(wrapper.text()).toContain('Cleanup pending')
    expect(wrapper.text()).toContain(zhCN.training_core.jobDetail.timeline.runnerUnbound)
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(get.mock.calls.filter(([url]) => url.endsWith('/timeline'))).toHaveLength(2)
    expect(wrapper.text()).toContain('Cleanup pending')
    expect(wrapper.text()).toContain(zhCN.training_core.jobDetail.timeline.loadFailed)
    expect(wrapper.text()).not.toContain(zhCN.training_core.jobDetail.timeline.noDiagnostics)
    wrapper.unmount()
  })

  it('humanizes raw diagnostics and stage rows while hiding internal codes, log chunks, and storage keys', async () => {
    const timelineRead = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        timeline: [
          { phase: 'submit', label: '提交', status: 'completed', started_at: '2026-11-24T01:54:00Z', ended_at: '2026-11-24T01:54:00Z', duration_seconds: 0, actor: 'admin', event_type: '' },
          { phase: 'training.job.submitted', label: '提交', status: 'completed', started_at: '2026-11-24T01:54:00Z', ended_at: '2026-11-24T01:54:00Z', duration_seconds: 0, actor: 'service-core', event_type: 'training.job.submitted' },
          { phase: 'queue', label: '入队/等待', status: 'completed', started_at: '2026-11-24T01:54:00Z', ended_at: '2026-11-24T01:54:04Z', duration_seconds: 4, actor: '', event_type: '' },
          { phase: 'run', label: '运行', status: 'error', started_at: '2026-11-24T01:54:04Z', ended_at: '2026-11-24T01:54:05Z', duration_seconds: 1, actor: 'compute-runner-env', error_code: 'exit_code', error_summary: 'exit_code=1', event_type: '' },
          { phase: 'log', label: 'INFO 日志分片 #1', status: 'completed', started_at: '2026-11-24T01:54:05Z', ended_at: '2026-11-24T01:54:05Z', duration_seconds: 0, actor: '', error_summary: 'object_key=logs/job-1/0001.log bytes=128 lines=4', event_type: 'runner.exec.log_chunk' },
        ],
        diagnostics: [
          {
            code: 'nonzero_exit',
            title: '进程非零退出',
            severity: 'error',
            summary: '任务以 exit_code=1 结束',
            suggestion: '查看 stderr/stdout 日志、入口命令和依赖安装输出后再重试。',
          },
        ],
        observability: { outbox_event_count: 1, log_chunk_count: 1, has_runner_exec_handle: true, assigned_node_uuids: ['node-1'] },
      },
    })
    const { wrapper, router } = await mountPage(
      async () => ({ status: 1, data: { list: [] } }),
      true,
      undefined,
      timelineRead,
      'failed',
    )
    await router.push('/plugins/training-core/jobs/job-1?tab=timeline')
    await flushPromises()

    const text = wrapper.text()
    expect(text).not.toContain('nonzero_exit')
    expect(text).not.toContain('exit_code=1')
    expect(text).not.toContain('进程非零退出')
    expect(text).not.toContain('入队/等待')
    expect(text).not.toContain('object_key=')
    expect(text).not.toContain('日志分片 #1')
    expect(text).not.toContain('compute-runner-env')
    expect(text).toContain(zhCN.training_core.jobDetail.diagnostics.nonzero_exit.title)
    expect(text).toContain(zhCN.training_core.jobDetail.timeline.phases.queue)
    expect(text).toContain(zhCN.training_core.jobDetail.timeline.actors.runner)
    expect(text).toContain(zhCN.training_core.jobDetail.timeline.runnerBound)

    const viewLogsBtn = wrapper.findAll('button').find(btn => btn.text() === zhCN.training_core.jobDetail.actions.viewLogs)
    expect(viewLogsBtn).toBeDefined()
    await viewLogsBtn!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.tab).toBe('logs')
    wrapper.unmount()
  })

  it('shows a retryable section error without claiming that results are empty', async () => {
    const read = vi.fn().mockRejectedValueOnce(new Error('unavailable')).mockResolvedValueOnce({ status: 1, data: { list: [] } })
    const { wrapper } = await mountPage(read)
    const resultError = () => wrapper.findAll('.alert').find(alert => alert.text().includes('无法加载产出物，请重试'))
    expect(resultError()).toBeDefined()
    expect(wrapper.text()).not.toContain('暂无产出物')
    expect(wrapper.text()).toContain('暂无 Checkpoint')
    await resultError()!.find('button').trigger('click')
    await flushPromises()
    expect(resultError()).toBeUndefined()
    expect(wrapper.text()).toContain('暂无产出物')
    wrapper.unmount()
  })

  it('retries a failed section while a different section is still loading', async () => {
    const read = vi.fn().mockRejectedValueOnce(new Error('unavailable')).mockResolvedValueOnce({ status: 1, data: { list: [] } })
    let finishCheckpoint: (value: unknown) => void = () => undefined
    const { wrapper, get } = await mountPage(read, true, () => new Promise(resolve => { finishCheckpoint = resolve }))
    const resultError = () => wrapper.findAll('.alert').find(alert => alert.text().includes('无法加载产出物，请重试'))
    expect(resultError()).toBeDefined()
    expect(wrapper.text()).not.toContain('暂无 Checkpoint')
    await resultError()!.find('button').trigger('click')
    await flushPromises()
    expect(read).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('暂无产出物')
    expect(get.mock.calls.filter(([url]) => url.endsWith('/checkpoints'))).toHaveLength(1)
    finishCheckpoint({ status: 1, data: { list: [] } })
    await flushPromises()
    wrapper.unmount()
  })

  it('restores tab history while preserving unrelated URL state and blocks unreadable result tabs', async () => {
    const { wrapper, router } = await mountPage(async () => ({ status: 1, data: { list: [] } }))
    const tabs = wrapper.findComponent({ name: 'VTabs' })
    expect(tabs.props('modelValue')).toBe('artifacts')
    tabs.vm.$emit('update:modelValue', 'models')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ tab: 'models', keep: 'value' })
    expect(router.currentRoute.value.hash).toBe('#results')
    router.back()
    await flushPromises()
    expect(tabs.props('modelValue')).toBe('artifacts')
    wrapper.unmount()

    const limited = await mountPage(async () => ({ status: 1, data: { list: [] } }), false)
    expect(limited.wrapper.findComponent({ name: 'VTabs' }).props('modelValue')).toBe('overview')
    expect(limited.get.mock.calls.some(([url]) => /\/(artifacts|checkpoints|model-versions)$/.test(url))).toBe(false)
    limited.wrapper.unmount()
  })
})
