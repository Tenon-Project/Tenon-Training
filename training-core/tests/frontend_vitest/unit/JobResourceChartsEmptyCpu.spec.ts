import { mount } from '@vue/test-utils'
import { ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (_key: string, fallback?: string) => fallback ?? _key }),
}))

const resourceFixture = vi.hoisted(() => ({ gpu: false, task: false, capacity: null as number | null, cpuPercent: null as number | null, raw: 120.77586494, over: false }))
vi.mock('@plugin/composables/useJobResourceSeries.ts', () => ({
  useJobResourceSeries: () => ({
    series: ref({
      precision: { node: 'none', accelerator: resourceFixture.gpu ? 'allocated_device' : 'none', task: resourceFixture.task ? 'cgroup' : 'none' },
      node_series: [],
      task_cpu_capacity_cores: resourceFixture.capacity,
      task_cpu_capacity_source: resourceFixture.capacity !== null ? 'dispatch_allocation' : null,
      task_series: resourceFixture.task ? [{ ts: 1000, cpu_usage: resourceFixture.raw, cpu_usage_percent: resourceFixture.cpuPercent, cpu_used_cores: resourceFixture.raw / 100, cpu_over_capacity: resourceFixture.over, memory_used: 1024 ** 3, memory_usage: 20 }] : [],
      accelerator_series: resourceFixture.gpu ? [{ ts: 1000, accelerator_id: 'gpu-1', label: 'Tesla V100', gpu_util: 25, memory_used: 1024 ** 3, memory_usage: 5 }] : [],
      degraded: [],
    }),
    loading: ref(false),
    loadError: ref(''),
    range: ref('1h'),
    interval: ref('5m'),
    hasData: ref(false),
    isDegraded: ref(false),
    streamStatus: ref('open'),
    start: vi.fn(),
    reload: vi.fn(),
  }),
}))

vi.mock('@plugin/components/ResourceLineChart.vue', () => ({
  default: { props: ['series', 'title'], template: '<div class="chart-stub">{{ title }} {{ JSON.stringify(series) }}<slot name="footer" /></div>' },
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
  it('renders actual accelerator curves without the redundant paragraph or precision chip', () => {
    resourceFixture.gpu = true
    try {
      const wrapper = mount(JobResourceCharts, {
        props: { jobId: 'job-3', jobState: 'completed' },
        global: { stubs },
      })
      expect(wrapper.text()).toContain('加速器占用')
      expect(wrapper.text()).not.toContain('已分配 GPU 总量')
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

  it('keeps the generic wording for GPU jobs and shows SSE live badge when active', () => {
    const wrapper = mount(JobResourceCharts, {
      props: { jobId: 'job-2', jobState: 'completed', cpuOnly: false },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('可能未在受管节点上运行')
    expect(wrapper.find('[data-test="resource-sse-live"]').exists()).toBe(false)
    wrapper.unmount()

    const running = mount(JobResourceCharts, {
      props: { jobId: 'job-2', jobState: 'running', cpuOnly: false },
      global: { stubs },
    })
    expect(running.find('[data-test="resource-sse-live"]').exists()).toBe(true)
    running.unmount()
  })
})

describe('JobResourceCharts allocated CPU percentage', () => {
  it('shows measured 30.2% of 4 vCPU and does not display CPU raw 120.8 as a percent', () => {
    Object.assign(resourceFixture, { task: true, capacity: 4, cpuPercent: 30.193966235, over: false })
    try {
      const wrapper = mount(JobResourceCharts, { props: { jobId: 'job-cpu', jobState: 'completed', cpuOnly: true }, global: { stubs } })
      expect(wrapper.text()).toContain('30.193966235')
      expect(wrapper.text()).not.toContain('120.77586494')
      expect(wrapper.text()).not.toContain('未记录可信 CPU 分配额度')
      wrapper.unmount()
    } finally { Object.assign(resourceFixture, { task: false, capacity: null, cpuPercent: null, over: false }) }
  })
  it('displays actual equivalent cores for unknown allocation and overflow rather than an invented percentage', () => {
    Object.assign(resourceFixture, { task: true, capacity: null, cpuPercent: null, over: false })
    try {
      let wrapper = mount(JobResourceCharts, { props: { jobId: 'job-cpu', jobState: 'completed' }, global: { stubs } })
      expect(wrapper.text()).toContain('CPU 等效核心用量')
      expect(wrapper.text()).toContain('1.2077586494')
      expect(wrapper.text()).toContain('未记录可信 CPU 分配额度')
      wrapper.unmount()
      Object.assign(resourceFixture, { capacity: 1, cpuPercent: 100, over: true })
      wrapper = mount(JobResourceCharts, { props: { jobId: 'job-cpu', jobState: 'completed' }, global: { stubs } })
      expect(wrapper.text()).toContain('短时采样超过分配额度')
      expect(wrapper.text()).toContain('1.2077586494')
      expect(wrapper.text()).toContain('"value":100')
      wrapper.unmount()
    } finally { Object.assign(resourceFixture, { task: false, capacity: null, cpuPercent: null, over: false }) }
  })
})
