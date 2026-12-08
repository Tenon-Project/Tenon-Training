import { mount } from '@vue/test-utils'
import { ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'

vi.mock('../../../frontend/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (_key: string, fallback?: string) => fallback ?? _key }),
}))

vi.mock('../../../frontend/composables/useJobResourceSeries.ts', () => ({
  useJobResourceSeries: () => ({
    series: ref({
      precision: { node: 'none', accelerator: 'none', task: 'none' },
      node_series: [],
      task_series: [],
      accelerator_series: [],
      degraded: [],
    }),
    loading: ref(false),
    loadError: ref(''),
    range: ref('1h'),
    interval: ref('5m'),
    hasData: ref(false),
    isDegraded: ref(false),
    reload: vi.fn(),
  }),
}))

vi.mock('../../../frontend/components/ResourceLineChart.vue', () => ({
  default: { template: '<div class="chart-stub" />' },
}))

import JobResourceCharts from '../../../frontend/components/JobResourceCharts.vue'

const stubs = {
  VBtnToggle: { template: '<div><slot /></div>' },
  VBtn: { template: '<button type="button"><slot /></button>' },
  VSelect: { template: '<div />' },
  VSpacer: { template: '<span />' },
  VAlert: { template: '<div><slot /></div>' },
  VCard: { template: '<section><slot /></section>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VCardText: { template: '<div><slot /></div>' },
  VChip: { template: '<span><slot /></span>' },
  VDivider: { template: '<hr />' },
  VIcon: { template: '<i />' },
  VSkeletonLoader: { template: '<div class="skeleton" />' },
  VProgressLinear: { template: '<div class="progress" />' },
}

describe('JobResourceCharts CPU empty state', () => {
  it('uses CPU-specific wording instead of implying the job ran outside managed nodes', () => {
    const wrapper = mount(JobResourceCharts, {
      props: { jobId: 'job-1', jobState: 'completed', cpuOnly: true },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('该 CPU 任务暂无资源采样')
    expect(wrapper.text()).not.toContain('可能未在受管节点上运行')
    wrapper.unmount()
  })

  it('keeps the generic wording for GPU jobs', () => {
    const wrapper = mount(JobResourceCharts, {
      props: { jobId: 'job-2', jobState: 'completed', cpuOnly: false },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('可能未在受管节点上运行')
    wrapper.unmount()
  })
})
