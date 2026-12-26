import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import TrainingJobDetail from '@plugin/TrainingJobDetail.vue'

const routeState = reactive<{ params: Record<string, string>; query: Record<string, string>; path: string; hash: string }>({
  params: { jobId: 'job-1' },
  query: { tab: 'metrics' },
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
    'JobLifecycleRail JobDetailHeader JobArtifactsTable JobDeclaredOutputs JobCheckpointsTable LogTail JobResourceCharts UserIdentity UnifiedTimelinePanel VAlert VBtn VCard VCardActions VCardText VCardTitle VChip VCol VContainer VDialog VDivider VForm VIcon VProgressLinear VRow VSelect VSkeletonLoader VSpacer VSwitch VTab VTable VTabs VTextarea VTextField VWindow VWindowItem'
      .split(' ')
      .map(name => [name, { template: '<div><slot /></div>' }]),
  ),
  RunMetricPanel: {
    name: 'RunMetricPanel',
    props: ['runId', 'poll'],
    emits: ['metrics-loaded'],
    template: '<div data-test="run-metric-panel">{{ runId }}</div>',
  },
  JobMetricPanel: {
    name: 'JobMetricPanel',
    props: ['jobId', 'finished', 'hideWhenEmpty', 'paused'],
    emits: ['metrics-loaded'],
    template: '<div data-test="job-metric-panel">{{ jobId }}</div>',
  },
}

function buildMockGet() {
  return vi.fn().mockImplementation((url: string) => {
    if (url.includes('/tracking/runs')) {
      return Promise.resolve({ list: [{ id: 'run-linked-42', job_id: 'job-1', project_id: 'proj-1', experiment_id: 'exp-1' }] })
    }
    if (url.includes('/jobs/job-1/timeline')) {
      return Promise.resolve({ events: [], diagnostics: [] })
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
      state: 'completed',
      entrypoint: 'train.py',
      gpu_request: { kind: 'gpu', count: 1 },
    })
  })
}

describe('TrainingJobDetail metrics tab (U-24)', () => {
  it('fetches linked tracking run for job and embeds RunMetricPanel', async () => {
    const get = buildMockGet()

    const wrapper = mount(TrainingJobDetail, {
      global: {
        stubs,
        provide: {
          httpClient: { get, post: vi.fn() },
          pluginFrontendHost: {
            notify: vi.fn(),
            confirm: vi.fn().mockResolvedValue(true),
            hasPermission: () => true,
          },
          pluginSDK: { i18n: (_key: string, fallback?: string) => fallback || _key },
        },
      },
    })

    await flushPromises()
    const panel = wrapper.find('[data-test="run-metric-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('run-linked-42')
    wrapper.unmount()
  })

  it('hides duplicate JobMetricPanel when linked run already projects all runner metrics', async () => {
    const get = buildMockGet()
    const wrapper = mount(TrainingJobDetail, {
      global: {
        stubs,
        provide: {
          httpClient: { get, post: vi.fn() },
          pluginFrontendHost: {
            notify: vi.fn(),
            confirm: vi.fn().mockResolvedValue(true),
            hasPermission: () => true,
          },
          pluginSDK: { i18n: (_key: string, fallback?: string) => fallback || _key },
        },
      },
    })

    await flushPromises()
    const jobPanel = wrapper.getComponent({ name: 'JobMetricPanel' })
    const runPanel = wrapper.getComponent({ name: 'RunMetricPanel' })

    const entries = [{ name: 'batch', source: 'runner', points:[[1,0],[2,1]] },{ name:'loss',source:'runner',points:[[1,0.5],[2,0.3]] }]
    jobPanel.vm.$emit('metrics-loaded', {complete:true,entries})
    runPanel.vm.$emit('metrics-loaded', {complete:true,entries})
    await flushPromises()

    expect(wrapper.get('[data-test="job-metric-section"]').attributes('style')).toContain('display: none')
    expect(jobPanel.props('paused')).not.toBe(true) // keep actual source polling even when exact duplicate
    expect(wrapper.get('[data-test="job-metrics-surface"]').text()).toContain('训练曲线')
    expect(wrapper.get('[data-test="job-metrics-surface"]').text()).not.toContain('SDK 上报曲线')

    // A metric with identical name but missing or mismatching point is not an exact projection.
    runPanel.vm.$emit('metrics-loaded', {complete:true,entries:[entries[0],{...entries[1],points:[[1,0.5]]}]})
    await flushPromises()
    expect(wrapper.get('[data-test="job-metric-section"]').attributes('style') || '').not.toContain('display: none')
    runPanel.vm.$emit('metrics-loaded', {complete:true,entries:[entries[0],{...entries[1],points:[[1,0.5],[2,9]]}]})
    await flushPromises()
    expect(wrapper.get('[data-test="job-metric-section"]').attributes('style') || '').not.toContain('display: none')
    runPanel.vm.$emit('metrics-loaded', {complete:true,entries})
    await flushPromises()
    expect(wrapper.get('[data-test="job-metric-section"]').attributes('style')).toContain('display: none')
    // A server-limited curve is also not proven complete.
    runPanel.vm.$emit('metrics-loaded', {complete:false,entries})
    await flushPromises()
    expect(wrapper.get('[data-test="job-metric-section"]').attributes('style') || '').not.toContain('display: none')
    runPanel.vm.$emit('metrics-loaded', {complete:true,entries})
    jobPanel.vm.$emit('metrics-loaded', {complete:true,entries:[...entries,{name:'extra_job_metric',source:'runner',points:[[1,2]]}]})
    await flushPromises()
    expect(wrapper.get('[data-test="job-metric-section"]').attributes('style') || '').not.toContain('display: none')
    expect(jobPanel.props('paused')).not.toBe(true)
    expect(wrapper.get('[data-test="job-metrics-surface"]').text()).toContain('训练曲线')
    wrapper.unmount()
  })
})
