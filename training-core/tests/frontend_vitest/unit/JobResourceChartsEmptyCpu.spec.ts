import { mount } from '@vue/test-utils'
import { ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (_key: string, fallback?: string) => fallback ?? _key }),
}))

const resourceFixture = vi.hoisted(() => ({ gpu: false }))
vi.mock('@plugin/composables/useJobResourceSeries.ts', () => ({
  useJobResourceSeries: () => ({
    series: ref({
      precision: { node: 'none', accelerator: resourceFixture.gpu ? 'allocated_device' : 'none', task: 'none' },
      node_series: [],
      task_series: [],
      accelerator_series: resourceFixture.gpu ? [{ ts: 1000, accelerator_id: 'gpu-1', label: 'Tesla V100', gpu_util: 25, memory_used: 1024 ** 3, memory_usage: 5 }] : [],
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

vi.mock('@plugin/components/ResourceLineChart.vue', () => ({
  default: { template: '<div class="chart-stub" />' },
}))

import JobResourceCharts from '@plugin/components/JobResourceCharts.vue'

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
  it('keeps the allocated-device precision chip and actual curves without the redundant paragraph', () => {
    resourceFixture.gpu = true
    try {
      const wrapper = mount(JobResourceCharts, {
        props: { jobId: 'job-3', jobState: 'completed' },
        global: { stubs },
      })
      expect(wrapper.text()).toContain('加速器占用')
      expect(wrapper.text()).toContain('已分配 GPU 总量')
      expect(wrapper.text()).toContain('Tesla V100')
      expect(wrapper.findAll('.chart-stub').length).toBeGreaterThan(0)
      expect(wrapper.text()).not.toContain('同设备上的其他进程')
      wrapper.unmount()
    } finally {
      resourceFixture.gpu = false
    }
  })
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
