import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import JobArtifactsTable from '@plugin/components/JobArtifactsTable.vue'
import TensorBoardSessionsPanel from '@plugin/TensorBoardSessionsPanel.vue'
import DatasetImportJobsPanel from '@plugin/components/DatasetImportJobsPanel.vue'
import HpoStudyDetailPanel from '@plugin/components/HpoStudyDetailPanel.vue'
import TrainingJobDetail from '@plugin/TrainingJobDetail.vue'
import zhCN from '@plugin/i18n/zh-CN.json'

function translate(key: string, params?: Record<string, string | number>): string {
  const value = key.split('.').reduce<unknown>((acc, seg) => (
    acc && typeof acc === 'object' ? (acc as Record<string, unknown>)[seg] : undefined
  ), zhCN)
  let text = typeof value === 'string' ? value : key
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      text = text.replace(`{${k}}`, String(v))
    }
  }
  return text
}

const slot = { template: '<div><slot /><slot name="title" /><slot name="append" /></div>' }

describe('Audit fixes UI coverage (U-24, U-28, U-32, E31, E126, E145)', () => {
  it('E126: JobArtifactsTable marks only missing objects and disables their download', () => {
    const wrapper = mount(JobArtifactsTable, {
      props: {
        items: [
          { id: 'a1', name: 'best.pt', artifact_type: 'model', object_key: 'k/best.pt', size_bytes: 128, sha256: 'a'.repeat(64), object_status: 'verified' },
          { id: 'a2', name: 'lost.pt', artifact_type: 'model', object_key: 'k/lost.pt', size_bytes: 64, sha256: 'b'.repeat(64), object_status: 'missing' },
        ],
        canDelete: false,
        busy: false,
        downloadingId: '',
        deletingId: '',
      },
      global: {
        provide: { pluginSDK: { i18n: translate } },
        stubs: {
          VTable: { template: '<table><slot /></table>' },
          VChip: { template: '<span v-bind="$attrs"><slot /></span>' },
          VBtn: { props: ['disabled', 'ariaLabel', 'title'], template: '<button :disabled="disabled" :aria-label="ariaLabel" :title="title"><slot /></button>' },
        },
      },
    })
    expect(wrapper.find('[data-test="artifact-object-verified"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('best.pt')
    expect(wrapper.find('[data-test="artifact-object-missing"]').text()).toContain('对象缺失')
    const downloadBtns = wrapper.findAll('button[aria-label="下载"]')
    expect(downloadBtns[0].attributes('disabled')).toBeUndefined()
    expect(downloadBtns[1].attributes('disabled')).toBeDefined()
  })

  it('U-28: TensorBoardSessionsPanel exposes Retry on failed sessions and calls extend endpoint', async () => {
    const get = vi.fn().mockResolvedValue([
      {
        id: 'tb-failed',
        status: 'failed',
        proxy_path: '/tb/tb-failed',
        owner_name: 'admin',
        expires_at: '2026-12-15T00:00:00Z',
        error_message: 'event file unreadable',
      },
    ])
    const post = vi.fn().mockResolvedValue({ id: 'tb-failed', status: 'preparing' })
    const wrapper = mount(TensorBoardSessionsPanel, {
      props: { projectId: 'proj-1', canManage: true },
      global: {
        provide: {
          pluginSDK: { i18n: translate },
          httpClient: { get, post },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          VCard: slot, VCardTitle: slot, VCardText: slot, VCardActions: slot,
          VList: slot, VListItem: slot, VListItemTitle: slot, VListItemSubtitle: slot,
          VChip: { template: '<span><slot /></span>' },
          VBtn: { props: ['disabled', 'loading'], emits: ['click'], template: '<button v-bind="$attrs" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>' },
          VAlert: slot, VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
          VSpacer: true, VIcon: true, VProgressLinear: true, VTextField: true,
        },
      },
    })
    await flushPromises()
    const retryBtn = wrapper.find('[data-test="tb-retry-session"]')
    expect(retryBtn.exists()).toBe(true)
    await retryBtn.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(expect.stringContaining('/tensorboard-sessions/tb-failed/extend'), { expires_seconds: 3600 }, expect.objectContaining({ suppressErrorToast: true }))
  })

  it('E31: DatasetImportJobsPanel renders one-click Resubmit on stalled jobs and calls resubmit endpoint', async () => {
    const get = vi.fn().mockResolvedValue({
      list: [{
        id: 'imp-1', provider: 'hf', repo_id: 'org/my-ds', revision: 'main',
        state: 'running', stalled: true, total_files: 10, processed_files: 1, total_bytes: 1024,
      }],
    })
    const post = vi.fn().mockResolvedValue({ id: 'imp-1', state: 'queued' })
    const wrapper = mount(DatasetImportJobsPanel, {
      props: { projectId: 'proj-1', canWrite: true },
      global: {
        provide: { pluginSDK: { i18n: translate }, httpClient: { get, post } },
        stubs: {
          VIcon: true, VAlert: slot, VProgressCircular: true, VProgressLinear: true,
          ProviderLogo: true,
          VBtn: { props: ['disabled', 'loading'], emits: ['click'], template: '<button v-bind="$attrs" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>' },
        },
      },
    })
    await flushPromises()
    const resubmitBtn = wrapper.find('[data-test="import-job-resubmit"]')
    expect(resubmitBtn.exists()).toBe(true)
    await resubmitBtn.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      expect.stringContaining('/projects/proj-1/dataset-imports/imp-1/resubmit'),
      {},
      expect.objectContaining({ suppressErrorToast: true }),
    )
  })

  it('E145: HpoStudyDetailPanel renders trial job link and budget/metric_missing/cancelled reasons', () => {
    const wrapper = mount(HpoStudyDetailPanel, {
      props: {
        study: {
          id: 'study-1', project_id: 'proj-1', experiment_id: 'exp-1', name: 'S1',
          strategy: 'random', objective_metric: 'loss', direction: 'minimize',
          max_trials: 4, max_concurrent_trials: 1, max_total_gpu_hours: '10',
          state: 'failed', search_space: {}, job_template: { entrypoint: 'train.py', env_preset_version_id: 'env-1' },
          asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100,
          created_by_user_id: 1, created_at: '2026-12-14T00:00:00Z', updated_at: '2026-12-14T00:00:00Z',
          trial_count: 2, completed_trial_count: 0, best_objective_value: null, best_trial_no: null,
        },
        trials: [
          { id: 't1', study_id: 'study-1', trial_no: 1, state: 'failed', failure_type: 'user_code', failure_code: 'metric_missing', job_id: 'job-111', params: { lr: 0.1 }, objective_value: null, rung: 0 },
          { id: 't2', study_id: 'study-1', trial_no: 2, state: 'cancelled', failure_type: 'resource', failure_code: 'budget', job_id: 'job-222', params: { lr: 0.2 }, objective_value: null, rung: 0 },
          { id: 't3', study_id: 'study-1', trial_no: 3, state: 'cancelled', failure_type: '', failure_code: '', job_id: 'job-333', params: { lr: 0.3 }, objective_value: null, rung: 0 },
        ],
        trialsLoading: false,
        trialsError: '',
        loading: false,
        canWrite: false,
        actionBusy: false,
      },
      global: {
        provide: { pluginSDK: { i18n: translate } },
        stubs: {
          RouterLink: { props: ['to'], template: '<a :href="to" v-bind="$attrs"><slot /></a>' },
          VBtn: slot, VChip: { template: '<span><slot /></span>' }, VIcon: true,
          VAlert: slot, VProgressCircular: true, VProgressLinear: true,
          VTable: { template: '<table><slot /></table>' }, PluginChart: true,
        },
      },
    })
    const links = wrapper.findAll('[data-test="trial-job-link"]')
    expect(links.length).toBeGreaterThanOrEqual(2)
    expect(links.some(a => a.attributes('href') === '/plugins/training-core/jobs/job-111')).toBe(true)
    expect(wrapper.text()).toContain('试验任务已完成但未上报目标指标')
    expect(wrapper.text()).toContain('项目或用户配额不足，未能提交试验任务')
    // 手动取消且无 failure_code/failure_type 的 trial 不应显示「失败原因未记录」
    expect(wrapper.text()).not.toContain('失败原因未记录')
  })

  it('U-24 & U-32: TrainingJobDetail displays failure_reason/failure_type and Resources -> Metrics link', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) }],
    })
    await router.push('/plugins/training-core/jobs/job-fail')
    await router.isReady()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/jobs/job-fail')) {
        return {
          status: 1,
          data: {
            id: 'job-fail', project_id: 'p1', experiment_id: 'e1', submitted_by_user_id: 1,
            state: 'failed', failure_type: 'process_exit', failure_reason: 'RuntimeError: CUDA OOM',
            exit_code: 1, entrypoint: 'train.py',
            gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
            priority: 0, max_runtime_seconds: 3600,
          },
        }
      }
      if (url.endsWith('/timeline')) return { status: 1, data: { timeline: [], diagnostics: [] } }
      return { status: 1, data: { list: [] } }
    })
    const wrapper = mount(TrainingJobDetail, {
      global: {
        plugins: [router],
        provide: {
          pluginSDK: { i18n: translate },
          httpClient: { get },
          pluginFrontendHost: { hasPermission: () => true, notify: vi.fn() },
        },
        stubs: {
          VContainer: slot, VProgressLinear: true, VSkeletonLoader: true, VIcon: true,
          VChip: { template: '<span><slot /></span>' }, VTabs: slot, VTab: slot,
          VWindow: slot, VWindowItem: slot, VCard: slot, VCardTitle: slot,
          VCardText: slot, VCardActions: slot, VDivider: true, VTable: slot,
          VRow: slot, VCol: slot, VDialog: true, VSpacer: true, VTextField: true,
          VSelect: true, VForm: slot, VAlert: slot,
          VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
          JobDetailHeader: true, JobLifecycleRail: true, JobStateBadge: true,
          LogTail: true, UserIdentity: true, UnifiedTimelinePanel: true,
          JobResourceCharts: true, RunMetricPanel: true,
        },
      },
    })
    await flushPromises()
    expect(wrapper.find('[data-test="job-failure-summary"]').text()).toContain('训练进程异常退出')
    expect(wrapper.find('[data-test="job-failure-summary"]').text()).toContain('RuntimeError: CUDA OOM')
    expect(wrapper.find('[data-test="job-diagnostics-failure-fallback"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="resources-to-metrics-hint"]').exists()).toBe(true)
  })

  it.each([
    { phase: 'initializing', state: 'dispatching', label: '初始化' },
    { phase: undefined, state: 'dispatching', label: '初始化' },
    { phase: 'running', state: 'running', label: '运行' },
    { phase: 'completed', state: 'completed', label: '完成' },
  ])('TrainingJobDetail retains lifecycle $state ($phase) without the redundant preparation message', async ({ phase, state, label }) => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) }],
    })
    await router.push('/plugins/training-core/jobs/job-phase')
    await router.isReady()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/jobs/job-phase')) {
        return {
          status: 1,
          data: {
            id: 'job-phase', project_id: 'p1', experiment_id: 'e1', submitted_by_user_id: 1,
            state, execution_phase: phase, runner_exec_handle: 'fixture-runner', assigned_node_uuids: ['fixture-node'],
            entrypoint: 'train.py',
            gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
            priority: 0, max_runtime_seconds: 3600,
          },
        }
      }
      if (url.endsWith('/timeline')) return { status: 1, data: { timeline: [], diagnostics: [] } }
      return { status: 1, data: { list: [] } }
    })
    const wrapper = mount(TrainingJobDetail, {
      global: {
        plugins: [router],
        provide: {
          pluginSDK: { i18n: translate },
          httpClient: { get },
          pluginFrontendHost: { hasPermission: () => true, notify: vi.fn() },
        },
        stubs: {
          VContainer: slot, VProgressLinear: true, VSkeletonLoader: true, VIcon: true,
          VChip: { template: '<span><slot /></span>' }, VTabs: slot, VTab: slot,
          VWindow: slot, VWindowItem: slot, VCard: slot, VCardTitle: slot,
          VCardText: slot, VCardActions: slot, VDivider: true, VTable: slot,
          VRow: slot, VCol: slot, VDialog: true, VSpacer: true, VTextField: true,
          VSelect: true, VForm: slot, VAlert: slot,
          VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
          JobDetailHeader: true, JobStateBadge: true,
          LogTail: true, UserIdentity: true, UnifiedTimelinePanel: true,
          JobResourceCharts: true, RunMetricPanel: true,
        },
      },
    })
    await flushPromises()
    expect(wrapper.find('.training-job-lifecycle [aria-current="step"]').text()).toContain(label)
    expect(wrapper.find('.training-job-detail__preparation-note').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('首次启动可能需要下载代码和安装依赖')
    expect(wrapper.find('[data-test="job-failure-summary"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('U-32: TrainingJobDetail does NOT render red failure alert on user-cancelled jobs', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) }],
    })
    await router.push('/plugins/training-core/jobs/job-cancel')
    await router.isReady()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/jobs/job-cancel')) {
        return {
          status: 1,
          data: {
            id: 'job-cancel', project_id: 'p1', experiment_id: 'e1', submitted_by_user_id: 1,
            state: 'cancelled', failure_type: 'user_cancelled', failure_reason: '用户已取消训练任务',
            exit_code: -15, entrypoint: 'train.py',
            gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
            priority: 0, max_runtime_seconds: 3600,
          },
        }
      }
      if (url.endsWith('/timeline')) return { status: 1, data: { timeline: [], diagnostics: [] } }
      return { status: 1, data: { list: [] } }
    })
    const wrapper = mount(TrainingJobDetail, {
      global: {
        plugins: [router],
        provide: {
          pluginSDK: { i18n: translate },
          httpClient: { get },
          pluginFrontendHost: { hasPermission: () => true, notify: vi.fn() },
        },
        stubs: {
          VContainer: slot, VProgressLinear: true, VSkeletonLoader: true, VIcon: true,
          VChip: { template: '<span><slot /></span>' }, VTabs: slot, VTab: slot,
          VWindow: slot, VWindowItem: slot, VCard: slot, VCardTitle: slot,
          VCardText: slot, VCardActions: slot, VDivider: true, VTable: slot,
          VRow: slot, VCol: slot, VDialog: true, VSpacer: true, VTextField: true,
          VSelect: true, VForm: slot, VAlert: slot,
          VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
          JobDetailHeader: true, JobLifecycleRail: true, JobStateBadge: true,
          LogTail: true, UserIdentity: true, UnifiedTimelinePanel: true,
          JobResourceCharts: true, RunMetricPanel: true,
        },
      },
    })
    await flushPromises()
    expect(wrapper.find('[data-test="job-failure-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="job-diagnostics-failure-fallback"]').exists()).toBe(false)
  })
})
