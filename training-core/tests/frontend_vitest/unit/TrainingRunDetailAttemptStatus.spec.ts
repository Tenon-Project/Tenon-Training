import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import TrainingRunDetail from '../../../frontend/TrainingRunDetail.vue'

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { runId: 'run-1' }, query: {} }),
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
}))

const stubs = Object.fromEntries(
  'VAlert VBtn VCard VCardText VCardTitle VChip VCol VContainer VDivider VIcon VList VListItem VListItemSubtitle VListItemTitle VProgressLinear VRow VSpacer VTab VTable VTabs VWindow VWindowItem RunMetricPanel TensorBoardSessionsPanel UnifiedTimelinePanel'
    .split(' ')
    .map(name => [name, { template: '<div><slot /></div>' }]),
)

describe('TrainingRunDetail attempt status mapping (U-23)', () => {
  it.each([
    ['completed', '已完成'],
    ['pending', '等待中'],
    ['preempted', '已抢占'],
    ['failed', '失败'],
  ])('maps attempt state %s to localized label %s instead of unknown', async (attemptState, expectedLabel) => {
    const get = vi.fn().mockResolvedValue({
      id: 'run-1',
      project_id: 'proj-1',
      experiment_id: 'exp-1',
      job_id: 'job-1',
      name: 'demo-run',
      status: 'finished',
      source: 'sdk',
      framework: 'pytorch',
      started_at: '2026-12-14T00:00:00Z',
      ended_at: '2026-12-14T00:05:00Z',
      params: [],
      tags: [],
      metrics_summary: [],
      artifact_refs: [],
      input_datasets: [],
      attempt: {
        id: 'att-1',
        attempt_no: 1,
        state: attemptState,
        exit_code: 0,
        runner_kind: 'venv',
      },
      job: { id: 'job-1', state: 'completed' },
    })

    const wrapper = mount(TrainingRunDetail, {
      props: { runId: 'run-1', embedded: true },
      global: {
        stubs,
        provide: {
          httpClient: { get, post: vi.fn() },
          pluginFrontendHost: { notify: vi.fn(), hasPermission: () => true },
          pluginSDK: { i18n: (_key: string, fallback?: string) => fallback || _key },
        },
      },
    })

    await flushPromises()
    expect(wrapper.text()).toContain(expectedLabel)
    expect(wrapper.text()).not.toContain('未知状态')
  })
})
