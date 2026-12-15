import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import TrainingJobDetail from '../../../frontend/TrainingJobDetail.vue'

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
    props: ['runId'],
    template: '<div data-test="run-metric-panel">{{ runId }}</div>',
  },
}

describe('TrainingJobDetail metrics tab (U-24)', () => {
  it('fetches linked tracking run for job and embeds RunMetricPanel', async () => {
    const get = vi.fn().mockImplementation((url: string) => {
      if (url.includes('/tracking/runs')) {
        return Promise.resolve({ list: [{ id: 'run-linked-42', job_id: 'job-1' }] })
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
})
