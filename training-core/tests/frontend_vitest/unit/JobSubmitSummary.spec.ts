import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import JobSubmitSummary from '../../../frontend/components/JobSubmitSummary.vue'

const stubs = {
  VCard: { template: '<section><slot /></section>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VChip: { template: '<span><slot /></span>' },
  VDivider: { template: '<hr />' },
  VIcon: { template: '<i />' },
  VBtn: { template: '<button><slot /></button>' },
  VProgressLinear: { template: '<div />' },
}

function mountSummary(overrides: Record<string, unknown> = {}) {
  return mount(JobSubmitSummary, {
    props: {
      projectLabel: '图像分类平台',
      experimentLabel: '动物识别实验',
      environmentLabel: 'PyTorch · v1',
      snapshotLabel: 'Git / abcdef123456',
      datasetLabel: '1 个版本',
      gpuCount: 2,
      vendor: 'NVIDIA',
      minMemoryGb: 24,
      freeGpus: 4,
      totalGpus: 6,
      runtimeLabel: '6 小时',
      priorityLabel: '高',
      secretCount: 1,
      ready: true,
      ...overrides,
    },
    global: { stubs },
  })
}

describe('JobSubmitSummary', () => {
  it('summarises only the actual reproducibility and resource constraints', () => {
    const wrapper = mountSummary()

    expect(wrapper.text()).toContain('可复现来源')
    expect(wrapper.text()).toContain('PyTorch · v1')
    expect(wrapper.text()).toContain('1 个版本')
    expect(wrapper.text()).toContain('2 张 · NVIDIA')
    expect(wrapper.text()).toContain('4 / 6 可用')
    expect(wrapper.text()).toContain('可提交')
    expect(wrapper.text()).not.toContain('预算')
    expect(wrapper.text()).not.toContain('价格')
  })

  it('clearly retains a pending status when constraints are incomplete', () => {
    const wrapper = mountSummary({
      vendor: '',
      minMemoryGb: 0,
      freeGpus: 0,
      totalGpus: 0,
      ready: false,
    })

    expect(wrapper.text()).toContain('待补全')
    expect(wrapper.text()).toContain('未限定')
    expect(wrapper.text()).toContain('请先补全环境和可用 GPU 约束。')
  })

  it.each([0, 2])('reports CPU capacity with %s available nodes', cpuNodes => {
    const wrapper = mountSummary({ resourceKind: 'cpu', cpuNodes, ready: false })

    expect(wrapper.text()).toContain(`${cpuNodes} 台节点可用`)
    expect(wrapper.text()).toContain('需要 1 台节点')
    expect(wrapper.text()).toContain(cpuNodes ? '任务将使用其中 1 台节点。' : '当前没有可运行 CPU 任务的节点。')
    expect(wrapper.text()).not.toContain('GPU')
    expect(wrapper.findComponent({ name: 'VProgressLinear' }).exists()).toBe(false)
  })

  it('U-37: renders explicit submit blockers visibly in the summary sidebar even when capacity is satisfied', () => {
    const wrapper = mountSummary({
      environmentLabel: '待选择',
      freeGpus: 4,
      totalGpus: 6,
      gpuCount: 1,
      ready: false,
      blockers: ['请选择运行环境', '请填写入口命令'],
    })

    expect(wrapper.text()).toContain('资源满足')
    expect(wrapper.text()).toContain('还不能提交，请先完成：')
    expect(wrapper.text()).toContain('请选择运行环境')
    expect(wrapper.text()).toContain('请填写入口命令')
    const blockersBox = wrapper.find('.training-job-submit-summary__blockers')
    expect(blockersBox.exists()).toBe(true)
    const submitBtn = wrapper.find('button[type="submit"]')
    expect(submitBtn.attributes('disabled')).toBeDefined()
    expect(submitBtn.attributes('aria-describedby')).toBe('training-job-submit-summary-blockers')
  })
})
