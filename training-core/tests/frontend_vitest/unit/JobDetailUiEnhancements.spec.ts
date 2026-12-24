import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (_key: string, fallback?: string) => fallback ?? _key }),
}))

vi.mock('@tenon/plugin-ui', () => ({
  PluginChart: defineComponent({
    name: 'PluginChart',
    props: {
      option: { type: Object, required: true },
      height: { type: String, default: '' },
    },
    template: '<div class="plugin-chart-stub" :data-height="height" />',
  }),
}))

import JobArtifactsTable from '@plugin/components/JobArtifactsTable.vue'
import JobCheckpointsTable from '@plugin/components/JobCheckpointsTable.vue'
import JobLifecycleRail from '@plugin/components/JobLifecycleRail.vue'
import ResourceLineChart from '@plugin/components/ResourceLineChart.vue'

const commonStubs = {
  VBtn: defineComponent({
    name: 'VBtn',
    props: ['disabled', 'loading', 'title', 'ariaLabel', 'icon'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled" :title="title" :aria-label="ariaLabel" @click="$emit(\'click\')"><slot /></button>',
  }),
  VChip: { template: '<span class="v-chip-stub"><slot /></span>' },
  VIcon: defineComponent({
    name: 'VIcon',
    props: ['icon'],
    template: '<i class="v-icon-stub">{{ icon }}</i>',
  }),
  VTable: { template: '<table><slot /></table>' },
}

const lifecycleSteps = [
  { state: 'queued', label: '排队', icon: 'mdi-clock-outline', detail: '2026/11/23 08:35' },
  { state: 'allocating', label: '调度', icon: 'mdi-cog-outline' },
  { state: 'dispatching', label: '派发', icon: 'mdi-send-outline' },
  { state: 'running', label: '运行', icon: 'mdi-play-circle-outline' },
  { state: 'completed', label: '完成', icon: 'mdi-check-circle-outline' },
]

describe('JobLifecycleRail states', () => {
  it('renders completed state across all segments and marks intermediate warning states cleanly', () => {
    const completed = mount(JobLifecycleRail, {
      props: { state: 'completed', steps: lifecycleSteps, label: '生命周期' },
      global: { stubs: commonStubs },
    })
    expect(completed.findAll('.training-job-lifecycle__marker--done')).toHaveLength(4)
    expect(completed.findAll('.training-job-lifecycle__marker--completed')).toHaveLength(1)
    expect(completed.findAll('.training-job-lifecycle__line--done')).toHaveLength(4)

    const blocked = mount(JobLifecycleRail, {
      props: { state: 'blocked_no_runner', steps: lifecycleSteps, label: '生命周期' },
      global: { stubs: commonStubs },
    })
    const segments = blocked.findAll('.training-job-lifecycle__segment')
    expect(segments[0].find('.training-job-lifecycle__marker').classes()).toContain('training-job-lifecycle__marker--done')
    expect(segments[1].find('.training-job-lifecycle__marker').classes()).toContain('training-job-lifecycle__marker--warning')

    const scheduled = mount(JobLifecycleRail, {
      props: { state: 'scheduled', steps: lifecycleSteps, label: '生命周期' },
      global: { stubs: commonStubs },
    })
    expect(scheduled.findAll('.training-job-lifecycle__marker--active')).toHaveLength(1)

    const cancelledWhileQueued = mount(JobLifecycleRail, {
      props: {
        state: 'cancelled',
        label: '生命周期',
        steps: [
          { state: 'queued', label: '排队', icon: 'mdi-clock-outline', reached: true },
          { state: 'allocating', label: '调度', icon: 'mdi-cog-outline', reached: false },
          { state: 'dispatching', label: '派发', icon: 'mdi-send-outline', reached: false },
          { state: 'running', label: '运行', icon: 'mdi-play-circle-outline', reached: false },
          { state: 'completed', label: '完成', icon: 'mdi-flag-outline', reached: false },
        ],
      },
      global: { stubs: commonStubs },
    })
    const cancelledSegments = cancelledWhileQueued.findAll('.training-job-lifecycle__segment')
    expect(cancelledSegments[0].find('.training-job-lifecycle__marker').classes()).toContain('training-job-lifecycle__marker--warning')
    // 取消不是成功：终点格用 stopped 语义而非 completed/pending。
    expect(cancelledSegments[4].find('.training-job-lifecycle__marker').classes()).toContain('training-job-lifecycle__marker--stopped')
    expect(cancelledWhileQueued.findAll('.training-job-lifecycle__line--done')).toHaveLength(0)

    const failedInRun = mount(JobLifecycleRail, {
      props: {
        state: 'failed',
        label: '生命周期',
        steps: [
          { state: 'queued', label: '排队', icon: 'mdi-clock-outline', reached: true },
          { state: 'allocating', label: '调度', icon: 'mdi-cog-outline', reached: true },
          { state: 'dispatching', label: '派发', icon: 'mdi-send-outline', reached: true },
          { state: 'running', label: '运行', icon: 'mdi-play-circle-outline', reached: true },
          { state: 'completed', label: '完成', icon: 'mdi-flag-outline', reached: false },
        ],
      },
      global: { stubs: commonStubs },
    })
    const failedSegments = failedInRun.findAll('.training-job-lifecycle__segment')
    expect(failedSegments[3].find('.training-job-lifecycle__marker').classes()).toContain('training-job-lifecycle__marker--error')
    // 「完成」节点反映任务是否成功结束，不反映流程是否走完：失败时必须显示
    // 失败语义，否则会出现「运行✗ 完成」并存的自相矛盾表现。
    expect(failedSegments[4].find('.training-job-lifecycle__marker').classes()).toContain('training-job-lifecycle__marker--error')
    expect(failedSegments[4].text()).toContain('完成')
  })
})

describe('ResourceLineChart presentation', () => {
  it('displays latest value pills, escapes tooltip labels, and renders bordered empty state', () => {
    const chart = mount(ResourceLineChart, {
      props: {
        yMax: 100,
        ySuffix: '%',
        series: [
          {
            label: 'CPU <node-1>',
            points: [
              { ts: 1700000000000, value: 24.4 },
              { ts: 1700000060000, value: 68.7 },
            ],
          },
        ],
        emptyText: '暂无数据',
      },
    })
    expect(chart.find('.resource-line-chart__metric-label').text()).toBe('CPU <node-1>')
    expect(chart.find('.resource-line-chart__metric-value').text()).toBe('68.7%')

    const stub = chart.findComponent({ name: 'PluginChart' })
    const option = stub.props('option') as {
      tooltip: { formatter: (params: Array<{ seriesName?: string; value?: [number, number] }>) => string }
    }
    const html = option.tooltip.formatter([{ seriesName: 'CPU <node-1>', value: [1700000060000, 68.7] }])
    expect(html).toContain('CPU &lt;node-1&gt;')
    expect(html).not.toContain('<node-1>')

    const empty = mount(ResourceLineChart, {
      props: { series: [], emptyText: '暂无采样' },
    })
    expect(empty.find('.resource-line-chart__empty').text()).toBe('暂无采样')
  })
})

describe('Job result table enhancements', () => {
  it('copies full sha256 when clicking hash copy button and respects busy disabled state', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    const sha256 = '61283176686b33a8cc4b81d7a6672be047fed8a161283176686b33a8cc4b81d7'
    const wrapper = mount(JobArtifactsTable, {
      props: {
        items: [
          {
            id: 'art-1',
            name: 'weights.pt',
            artifact_type: 'model',
            size_bytes: 2048,
            sha256,
            object_key: 'jobs/1/weights.pt',
            source: 'runner',
          },
        ],
        busy: false,
        downloadingId: '',
      },
      global: { stubs: commonStubs },
    })

    await wrapper.find('button[aria-label="复制"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith(sha256)

    await wrapper.setProps({ busy: true })
    const buttons = wrapper.findAll('button')
    expect(buttons).toHaveLength(2)
    expect(buttons.map(button => button.attributes('aria-label'))).toEqual(['已复制', 'training_core.jobDetail.actions.download'])
    for (const button of buttons) {
      expect(button.attributes('disabled')).toBeDefined()
    }
  })

  it('separates checkpoint markers and actions while keeping the policy column', async () => {
    const wrapper = mount(JobCheckpointsTable, {
      props: {
        items: [
          {
            id: 'cp-1',
            step: 500,
            metric_name: 'loss',
            metric_value: '0.12',
            retention_policy: 'keep_best',
            is_latest: true,
            is_best: true,
            artifact: { id: 'art-cp-1', object_key: 'checkpoints/step-500.pt' },
          },
        ],
        canWrite: true,
        busy: false,
        downloadingId: '',
        markingId: '',
      },
      global: { stubs: commonStubs },
    })

    expect(wrapper.find('tbody td:nth-child(5) .checkpoint-markers').exists()).toBe(true)
    expect(wrapper.find('tbody td:nth-child(5) .job-result-table__actions').exists()).toBe(false)
    expect(wrapper.find('tbody td:nth-child(6) .job-result-table__actions').exists()).toBe(true)
    expect(wrapper.find('tbody td:nth-child(3)').text()).toBeTruthy()
    const actions = wrapper.get('tbody td:nth-child(6)').findAll('button')
    await actions[0].trigger('click')
    await actions[1].trigger('click')
    await actions[2].trigger('click')
    expect(wrapper.emitted('download')).toEqual([['art-cp-1']])
    expect(wrapper.emitted('mark')).toEqual([['cp-1', 'latest'], ['cp-1', 'best']])
  })
})
