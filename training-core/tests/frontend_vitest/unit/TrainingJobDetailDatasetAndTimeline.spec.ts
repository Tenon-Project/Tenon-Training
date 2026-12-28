import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import TrainingJobDetail from '@plugin/TrainingJobDetail.vue'

const routeState = reactive<{ params: Record<string, string>; query: Record<string, string>; path: string; hash: string }>({
  params: { jobId: 'job-1' },
  query: {},
  path: '/plugins/training-core/jobs/job-1',
  hash: '',
})
const routerPush = vi.fn()

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: routerPush, back: vi.fn() }),
}))

const stubs = {
  ...Object.fromEntries(
    'JobLifecycleRail JobDetailHeader JobArtifactsTable JobDeclaredOutputs JobCheckpointsTable LogTail JobResourceCharts RunMetricPanel JobMetricPanel UserIdentity VAlert VBtn VCard VCardActions VCardText VCardTitle VChip VCol VContainer VDialog VDivider VForm VIcon VPagination VProgressLinear VRow VSelect VSkeletonLoader VSpacer VSwitch VTab VTable VTabs VTextarea VTextField VWindow VWindowItem'
      .split(' ')
      .map(name => [name, { template: '<div><slot /><slot name="title" /><slot name="append" /></div>' }]),
  ),
}

function mountJobDetail(options: {
  tab?: string
  permissions?: string[]
  jobPayload?: Record<string, unknown>
  timelinePayload?: Record<string, unknown>
  post?: ReturnType<typeof vi.fn>
  confirm?: ReturnType<typeof vi.fn>
  confirmApproval?: ReturnType<typeof vi.fn>
} = {}) {
  routeState.query = options.tab ? { tab: options.tab } : {}
  const allowed = new Set(options.permissions ?? [
    'plugin.training-core.job.read',
    'plugin.training-core.dataset.read',
    'plugin.training-core.env.read',
  ])
  const get = vi.fn().mockImplementation((url: string) => {
    if (url.includes('/jobs/job-1/timeline')) {
      return Promise.resolve(options.timelinePayload ?? {
        job_id: 'job-1',
        project_id: 'proj-1',
        state: 'failed',
        timeline: [],
        diagnostics: [],
        observability: { technical_event_count: 0 },
      })
    }
    if (url.includes('/jobs/job-1/artifacts') || url.includes('/jobs/job-1/checkpoints') || url.includes('/jobs/job-1/model-versions')) {
      return Promise.resolve({ list: [] })
    }
    if (url.includes('/projects/proj-1')) {
      return Promise.resolve({ id: 'proj-1', name: 'Demo Project' })
    }
    if (url.includes('/experiments/exp-1')) {
      return Promise.resolve({ id: 'exp-1', name: 'Demo Exp' })
    }
    return Promise.resolve({
      id: 'job-1',
      project_id: 'proj-1',
      experiment_id: 'exp-1',
      submitted_by_user_id: 1,
      state: 'failed',
      entrypoint: 'python train.py',
      gpu_request: { kind: 'gpu', count: 1 },
      dataset_version_ids: ['ver-1'],
      dataset_version_labels: ['Campus_in_yolov10 · #b0e8b9143d60'],
      dataset_version_refs: [
        {
          version_id: 'ver-1',
          dataset_id: 'ds-1',
          dataset_name: 'Campus_in_yolov10',
          version: 'b0e8b9143d60',
          label: 'Campus_in_yolov10 · #b0e8b9143d60',
          tags: [],
          branch_name: null,
          is_content_hash: true,
        },
      ],
      ...(options.jobPayload ?? {}),
    })
  })

  return mount(TrainingJobDetail, {
    global: {
      stubs,
      provide: {
        httpClient: { get, post: options.post ?? vi.fn() },
        pluginFrontendHost: {
          notify: vi.fn(),
          confirm: options.confirm ?? vi.fn().mockResolvedValue(true),
          confirmPendingApproval: options.confirmApproval,
          hasPermission: (perm: string) => allowed.has(perm),
        },
        pluginSDK: { i18n: (key: string) => key },
      },
    },
  })
}

describe('TrainingJobDetail dataset navigation and stage history', () => {
  beforeEach(() => {
    routerPush.mockReset()
  })

  it('renders dataset version as clickable link and navigates to DatasetDetail versions tab with versionId', async () => {
    const wrapper = mountJobDetail()
    await flushPromises()

    const link = wrapper.find('[data-test="job-dataset-link"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toBe('Campus_in_yolov10 · #b0e8b9143d60')
    expect(link.attributes('title')).toContain('内容哈希快照')

    await link.trigger('click')
    expect(routerPush).toHaveBeenCalledWith({
      path: '/plugins/training-core/datasets/ds-1',
      query: {
        projectId: 'proj-1',
        tab: 'versions',
        versionId: 'ver-1',
      },
    })
    wrapper.unmount()
  })

  it('hides clickable dataset link when user lacks dataset.read permission and omits click hint in tooltip', async () => {
    const wrapper = mountJobDetail({ permissions: ['plugin.training-core.job.read'] })
    await flushPromises()

    expect(wrapper.find('[data-test="job-dataset-link"]').exists()).toBe(false)
    const datasetRow = wrapper.find('[data-test="job-datasets"]')
    expect(datasetRow.text()).toContain('Campus_in_yolov10 · #b0e8b9143d60')
    const span = datasetRow.find('dd span')
    expect(span.attributes('title')).toContain('内容哈希快照')
    expect(span.attributes('title')).not.toContain('点击查看')
    wrapper.unmount()

    // 真实后端在无 dataset.read 权限时会省略 dataset_version_refs，验证回退到 dataset_version_labels。
    const fallbackWrapper = mountJobDetail({
      permissions: ['plugin.training-core.job.read'],
      jobPayload: { dataset_version_refs: undefined },
    })
    await flushPromises()
    expect(fallbackWrapper.find('[data-test="job-dataset-link"]').exists()).toBe(false)
    expect(fallbackWrapper.find('[data-test="job-datasets"]').text()).toContain('Campus_in_yolov10 · #b0e8b9143d60')
    fallbackWrapper.unmount()
  })

  it('aligns dataset_version_refs by version_id even when order differs from dataset_version_ids', async () => {
    const wrapper = mountJobDetail({
      jobPayload: {
        dataset_version_ids: ['11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'],
        dataset_version_labels: ['fallback-a', 'fallback-b'],
        dataset_version_refs: [
          { version_id: '22222222-2222-4222-8222-222222222222', dataset_id: 'ds-2', label: 'DS2:v2', version: 'v2', is_content_hash: false },
          { version_id: '11111111-1111-4111-8111-111111111111', dataset_id: 'ds-1', label: 'DS1:v1', version: 'v1', is_content_hash: false },
        ],
      },
    })
    await flushPromises()

    const links = wrapper.findAll('[data-test="job-dataset-link"]')
    expect(links).toHaveLength(2)
    expect(links[0]!.text()).toBe('DS1:v1')
    await links[0]!.trigger('click')
    expect(routerPush).toHaveBeenCalledWith({
      path: '/plugins/training-core/datasets/ds-1',
      query: { projectId: 'proj-1', tab: 'versions', versionId: '11111111-1111-4111-8111-111111111111' },
    })
    wrapper.unmount()
  })

  it('never guesses a dataset link from a missing version id or exposes an archived version as clickable', async () => {
    const wrapper = mountJobDetail({
      jobPayload: {
        dataset_version_ids: ['11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'],
        dataset_version_labels: ['known version one', 'known version two'],
        dataset_version_refs: [
          { dataset_id: 'ds-1', label: 'positional not verified' },
          { version_id: '22222222-2222-4222-8222-222222222222', dataset_id: 'ds-2', label: 'archived version', archived: true },
        ],
      },
    })
    await flushPromises()
    expect(wrapper.findAll('[data-test="job-dataset-link"]')).toHaveLength(0)
    const row=wrapper.find('[data-test="job-datasets"]')
    expect(row.text()).toContain('known version one')
    expect(row.text()).toContain('archived version')
    expect(row.text()).not.toContain('positional not verified')
    wrapper.unmount()
  })

  it('filters storage tombstone events, deduplicates settle, and localizes scheduler failure events', async () => {
    const wrapper = mountJobDetail({
      tab: 'timeline',
      timelinePayload: {
        job_id: 'job-1',
        project_id: 'proj-1',
        state: 'failed',
        diagnostics: [],
        observability: { technical_event_count: 1 },
        timeline: [
          { phase: 'queue', label: '排队等待', status: 'completed', started_at: '2026-12-25T04:13:00Z', ended_at: '2026-12-25T04:13:05Z', duration_seconds: 5, audit_event_id: '', event_type: '' },
          { phase: 'submit', label: '任务提交', status: 'completed', started_at: '2026-12-25T04:13:00Z', ended_at: '2026-12-25T04:13:00Z', duration_seconds: 0, audit_event_id: '', event_type: '' },
          { phase: 'initializing', label: '环境初始化', status: 'completed', started_at: '2026-12-25T04:13:05Z', ended_at: '2026-12-25T04:19:00Z', duration_seconds: 355, audit_event_id: '', event_type: '' },
          { phase: 'training.job.guarded_object.tombstone', label: 'training.job.guarded_object.tombstone', status: 'completed', started_at: '2026-12-25T04:24:01Z', ended_at: '2026-12-25T04:24:01Z', duration_seconds: 0, audit_event_id: 'ev-tombstone', event_type: 'training.job.guarded_object.tombstone' },
          { phase: 'training.observed.scheduler.job.failed', label: 'training.observed.scheduler.job.failed', status: 'error', started_at: '2026-12-25T04:24:00Z', ended_at: '2026-12-25T04:24:00Z', duration_seconds: 0, audit_event_id: 'ev-sched-fail', event_type: 'training.observed.scheduler.job.failed' },
          { phase: 'settle', label: '资源核算', status: 'completed', started_at: '2026-12-25T04:24:02Z', ended_at: '2026-12-25T04:24:02Z', duration_seconds: 0, audit_event_id: '', event_type: '' },
          { phase: 'training.job.settled', label: '资源核算', status: 'completed', started_at: '2026-12-25T04:24:02Z', ended_at: '2026-12-25T04:24:02Z', duration_seconds: 0, audit_event_id: 'ev-settled', event_type: 'training.job.settled' },
        ],
      },
    })
    await flushPromises()

    const table = wrapper.find('[data-test="job-stage-history"]')
    expect(table.exists()).toBe(true)
    const text = table.text()
    expect(text).toContain('任务提交')
    expect(text).toContain('排队等待')
    expect(text).toContain('环境初始化')
    expect(text).toContain('调度任务失败')
    expect(text).not.toContain('运行事件')
    expect(text).not.toContain('对象存储回收标记')

    const rows = table.findAll('tbody tr').map(row => row.text())
    expect(rows[0]).toContain('任务提交')
    expect(rows[1]).toContain('排队等待')
    expect(rows.filter(row => row.includes('资源核算')).length).toBe(1)
    wrapper.unmount()
  })

  it('allows clicking assigned nodes to open node control when user has node.view or node.edit permission', async () => {
    const wrapper = mountJobDetail({
      tab: 'timeline',
      permissions: ['plugin.training-core.job.read', 'node.view'],
      jobPayload: {
        assigned_nodes: [{ uuid: 'node-gpu-01', name: 'GPU Server', online: true }],
      },
    })
    await flushPromises()

    const diagLink = wrapper.find('[data-test="job-diagnostics-node-link"]')
    expect(diagLink.exists()).toBe(true)
    expect(diagLink.text()).toBe('GPU Server')

    await diagLink.trigger('click')
    expect(routerPush).toHaveBeenCalledWith({
      path: '/node_manager/node',
      query: { uuid: 'node-gpu-01' },
    })
    wrapper.unmount()
  })

  it('keeps assigned nodes as plain text when user lacks node management permission', async () => {
    const wrapper = mountJobDetail({
      tab: 'timeline',
      permissions: ['plugin.training-core.job.read'],
      jobPayload: {
        assigned_nodes: [{ uuid: 'node-gpu-01', name: 'GPU Server', online: true }],
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-test="job-diagnostics-node-link"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="job-overview-node-link"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="job-diagnostics-nodes"]').text()).toContain('GPU Server')
    wrapper.unmount()
  })
})

describe('paused artifact delivery', () => {
  it('does not invent recovery for historical failed or unreadable jobs', async () => {
    const wrapper = mountJobDetail({jobPayload:{state:'failed',artifact_collection_paused:false,artifact_collection_recoverable:false}})
    await flushPromises()
    expect(wrapper.find('[data-test="job-artifact-publication-paused"]').exists()).toBe(false)
    wrapper.unmount()
  })
  it('retains paused state on failed retry and requires a separate explicit discard confirmation', async () => {
    const post = vi.fn().mockRejectedValue(new Error('injected failure'))
    const confirm = vi.fn().mockResolvedValue(false)
    const wrapper = mountJobDetail({
      permissions:['plugin.training-core.job.read','plugin.training-core.artifact.read','plugin.training-core.artifact.write','plugin.training-core.job.delete'],
      jobPayload:{state:'running',execution_phase:'finalizing',artifact_collection_paused:true,artifact_collection_recoverable:true},post,confirm,
    })
    await flushPromises()
    const alert=wrapper.get('[data-test="job-artifact-publication-paused"]')
    const retry=alert.findAll('div').find(el=>el.text()==='training_core.artifactDelivery.recheckPublication')
    const discard=alert.findAll('div').find(el=>el.text()==='training_core.artifactDelivery.discardUnpublished')
    expect(retry).toBeTruthy();expect(discard).toBeTruthy()
    await retry!.trigger('click');await flushPromises()
    expect(post).toHaveBeenCalledWith(expect.stringContaining('/artifacts/retry'))
    expect(wrapper.find('[data-test="job-artifact-publication-paused"]').exists()).toBe(true)
    await discard!.trigger('click');await flushPromises()
    expect(confirm).toHaveBeenCalled();expect(post.mock.calls.filter(([url])=>String(url).includes('/artifacts/retry'))).toHaveLength(1);expect(post.mock.calls.some(([url])=>String(url).includes('/artifacts/discard'))).toBe(false)
    wrapper.unmount()
  })
})
