import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import JobResourceSelector from '@plugin/components/JobResourceSelector.vue'
import { nodeCpuArchitecture, nodeCpuModel, matchesComputeTotal } from '@plugin/composables/matchingGpuCapacity.ts'

const stubs = {
  VAlert: { template: '<aside><slot /></aside>' },
  VBtnToggle: {
    inheritAttrs: false,
    props: ['modelValue', 'mandatory', 'disabled', 'color'],
    template: '<div><slot /></div>',
  },
  VCol: { template: '<div><slot /></div>' },
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'value'],
    emits: ['click'],
    template: '<button v-bind="$attrs" type="button" :disabled="disabled" @click="$emit(\'click\')"><slot /></button>',
  },
  VTable: { template: '<table><slot /></table>' },
  VChip: { template: '<span><slot /></span>' },
  VIcon: { template: '<i />' },
  VRow: { template: '<div><slot /></div>' },
  VSelect: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled'],
    template: '<select v-bind="$attrs" :disabled="disabled"><slot /></select>',
  },
  VTextField: { template: '<input />' },
}

describe('JobResourceSelector', () => {
  it('allows an occupied matching GPU to be selected for queued execution', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'gpu', gpuCount: 1, vendor: 'nvidia', gpuModel: 'Tesla P4', minMemoryGb: 0, cpuCores: 4, memoryGib: 8 },
        capacity: {
          total_gpus_by_vendor: { nvidia: 1 }, free_gpus_by_vendor: { nvidia: 0 }, total_gpus: 1, free_gpus_total: 0,
          by_node: [{ node_uuid: 'p4', cpu_count: 8, memory_bytes: 16 * 1024 ** 3, free_cpu_count: 0, free_memory_bytes: 0, devices: [{ vendor: 'nvidia', model: 'Tesla P4', memory_gb: 7.5, busy: true }] }],
        },
      },
      global: { stubs: { ...stubs, VSwitch: true } },
    })
    expect(wrapper.get('[data-test="gpu-count-select"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('提交后将排队等待')
    expect(wrapper.text()).not.toContain('当前没有可调度的 GPU')
  })

  it('keeps architecture separate from CPU branding for current and legacy snapshots', () => {
    const current = { cpu_architecture: 'x86_64', cpu_model: 'AMD EPYC 7543' }
    const legacy = { cpu_model: 'aarch64' }
    expect(nodeCpuArchitecture(current)).toBe('x86_64')
    expect(nodeCpuModel(current)).toBe('AMD EPYC 7543')
    expect(nodeCpuArchitecture(legacy)).toBe('aarch64')
    expect(nodeCpuModel(legacy)).toBe('')
    const selector = { kind: 'gpu' as const, vendor: 'nvidia', gpuCount: 1, minMemoryGb: 0, cpuArchitecture: 'amd64', cpuModel: 'AMD EPYC 7543' }
    expect(matchesComputeTotal(current, selector)).toBe(true)
    expect(matchesComputeTotal(legacy, selector)).toBe(false)
  })

  it('disables GPU selection when the scheduler has no available inventory', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'gpu', gpuCount: 1, vendor: '', minMemoryGb: 0 },
        capacity: {
          total_gpus_by_vendor: {},
          free_gpus_by_vendor: {},
          total_gpus: 0,
          free_gpus_total: 0,
          by_node: [],
        },
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('当前没有可调度的 GPU')
    expect(wrapper.get('[data-test="gpu-count-select"]').attributes('disabled')).toBeDefined()
  })

  it('renders model inventory without exposing the scheduler node name', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'gpu', gpuCount: 1, vendor: 'nvidia', minMemoryGb: 0 },
        capacity: {
          total_gpus_by_vendor: { nvidia: 1 },
          free_gpus_by_vendor: { nvidia: 1 },
          total_gpus: 1,
          free_gpus_total: 1,
          by_node: [{
            devices: [{
              vendor: 'nvidia',
              model: 'H100',
              memory_gb: 80,
              busy: false,
            }],
          }],
        },
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('H100')
    expect(wrapper.text()).toContain('80 GB')
    expect(wrapper.text()).toContain('容量摘要')
    expect(wrapper.text()).not.toContain('node-a')
  })

  it('shows a memory warning for a selected low-memory GPU', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'gpu', gpuCount: 1, vendor: 'nvidia', gpuModel: 'Tesla P4', minMemoryGb: 0 },
        capacity: {
          total_gpus_by_vendor: { nvidia: 1 },
          free_gpus_by_vendor: { nvidia: 1 },
          total_gpus: 1,
          free_gpus_total: 1,
          by_node: [{
            devices: [{ vendor: 'nvidia', model: 'Tesla P4', memory_gb: 7.5, busy: false }],
          }],
        },
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('所选 GPU 单卡显存不超过 8 GiB')
  })

  it('retains aggregate inventory when node details are unavailable', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'gpu', gpuCount: 1, vendor: 'nvidia', minMemoryGb: 0 },
        capacity: {
          total_gpus_by_vendor: { nvidia: 4 },
          free_gpus_by_vendor: { nvidia: 4 },
          total_gpus: 4,
          free_gpus_total: 4,
          by_node: [
            { devices: [] },
            { devices: [] },
          ],
        },
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('可用 GPU')
    expect(wrapper.find('[data-test="node-checkbox"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="topology-mode"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('GPU-A')
    expect(wrapper.text()).not.toContain('GPU-B')
  })

  it('changes the card count independently on each pinned node', async () => {
    const device = { vendor: 'nvidia', model: 'H100', memory_gb: 80, busy: false }
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: {
          kind: 'gpu', gpuCount: 1, vendor: 'nvidia', gpuModel: 'H100', minMemoryGb: 80, manualNodes: true,
          nodes: [{ nodeId: 'node-a', gpuCount: 1 }, { nodeId: 'node-b', gpuCount: 1 }],
        },
        capacity: {
          total_gpus_by_vendor: { nvidia: 3 }, free_gpus_by_vendor: { nvidia: 3 },
          total_gpus: 3, free_gpus_total: 3,
          by_node: [
            { node_uuid: 'node-a', node_name: '节点甲', devices: [device] },
            { node_uuid: 'node-b', node_name: '节点乙', devices: [device, device] },
          ],
        },
      },
      global: { stubs: { ...stubs, VSwitch: true } },
    })

    await wrapper.get('select[aria-label="节点乙 的 GPU 卡数"]').setValue('2')
    expect(wrapper.emitted('update:modelValue')?.[0]?.[0]).toMatchObject({
      nodes: [{ nodeId: 'node-a', gpuCount: 1 }, { nodeId: 'node-b', gpuCount: 2 }],
    })
  })

  it('renders CPU slot selection with hidden GPU fields and available node count', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'cpu', gpuCount: 1, vendor: '', minMemoryGb: 0 },
        capacity: {
          total_gpus_by_vendor: {},
          free_gpus_by_vendor: {},
          total_gpus: 0,
          free_gpus_total: 0,
          cpu_nodes: 2,
          by_node: [],
        },
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('CPU 任务 · 单节点执行槽')
    expect(wrapper.text()).toContain('可用 CPU 节点')
    expect(wrapper.find('[data-test="gpu-count-select"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('当前没有可调度的 GPU')
  })

  it('warns when no online node can schedule CPU jobs', () => {
    const wrapper = mount(JobResourceSelector, {
      props: {
        modelValue: { kind: 'cpu', gpuCount: 1, vendor: '', minMemoryGb: 0 },
        capacity: {
          total_gpus_by_vendor: {},
          free_gpus_by_vendor: {},
          total_gpus: 0,
          free_gpus_total: 0,
          cpu_nodes: 0,
          by_node: [],
        },
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('没有可调度 CPU 任务的在线节点')
  })
})
