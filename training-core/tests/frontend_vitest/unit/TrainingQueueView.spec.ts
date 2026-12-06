import { flushPromises, mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import TrainingQueueView from '../../../frontend/TrainingQueueView.vue'

const stubs = {
  VAlert: { template: '<aside v-bind="$attrs"><slot /><slot name="append" /></aside>' },
  VBtn: {
    inheritAttrs: false,
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section v-bind="$attrs"><slot /></section>' },
  VCardActions: { template: '<footer v-bind="$attrs"><slot /></footer>' },
  VCardText: { template: '<div v-bind="$attrs"><slot /></div>' },
  VCardTitle: { template: '<header v-bind="$attrs"><slot /></header>' },
  VChip: { template: '<span v-bind="$attrs"><slot /></span>' },
  VContainer: { template: '<main v-bind="$attrs"><slot /></main>' },
  VDataTable: { template: '<div v-bind="$attrs"><slot name="no-data" /></div>' },
  VDialog: { template: '<div v-bind="$attrs"><slot /></div>' },
  VIcon: { template: '<i v-bind="$attrs"><slot /></i>' },
  VNavigationDrawer: { template: '<aside v-if="modelValue" v-bind="$attrs"><slot /></aside>', props: { modelValue: Boolean } },
  VProgressLinear: { template: '<div v-bind="$attrs" />' },
  VSelect: { template: '<select v-bind="$attrs" />' },
  VSpacer: { template: '<span />' },
  VTextField: { template: '<input v-bind="$attrs" />' },
}

/** 构造一条与队列快照 list 契约一致的队列行。 */
function queueRow() {
  return {
    entry_id: 'entry-internal-id',
    job_id: 'job-internal-id',
    entrypoint: 'train.py',
    state: 'waiting',
    queue_position: 2,
    priority: 4,
    wait_seconds: 75,
    estimated_wait_seconds: 180,
    unscheduled_reason: '等待可用 GPU',
    attempts: 1,
    submitted_at_ts: 1720000000,
  }
}

/** 打开首条队列条目的详情：桌面表格在此桩环境下不渲染操作列，故用移动卡片点击这一真实入口。 */
async function openFirstEntryDetail(wrapper: VueWrapper) {
  await wrapper.find('.training-queue-view__mobile-card').trigger('click')
  await flushPromises()
}

function mountQueue(get: ReturnType<typeof vi.fn>, permissions?: string[]) {
  const hasPermission = permissions
    ? vi.fn((code: string) => permissions.includes(code))
    : vi.fn(() => true)
  return mount(TrainingQueueView, {
    global: {
      provide: {
        httpClient: { get, post: vi.fn() },
        pluginFrontendHost: { hasPermission, notify: vi.fn() },
      },
      stubs,
    },
  })
}

describe('TrainingQueueView', () => {
  it('renders a themed mobile card for a real queue row without exposing its internal job id', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: { list: [queueRow()], counts_by_state: { waiting: 1 } },
    })
    const wrapper = mountQueue(get)
    await flushPromises()

    const card = wrapper.find('.training-queue-view__mobile-card')
    expect(card.exists()).toBe(true)
    expect(card.text()).toContain('train.py')
    expect(card.text()).toContain('等待')
    expect(card.text()).toContain('1 分 15 秒')
    expect(card.text()).not.toContain('job-internal-id')
    expect(card.text()).not.toContain('entry-internal-id')
  })

  it('keeps the mobile empty state when the real queue response is empty', async () => {
    const get = vi.fn().mockResolvedValue({ status: 1, data: { list: [], counts_by_state: {} } })
    const wrapper = mountQueue(get)
    await flushPromises()

    expect(wrapper.find('.training-queue-view__mobile-empty').exists()).toBe(true)
    expect(wrapper.find('.training-queue-view__mobile-card').exists()).toBe(false)
  })

  it('does not keep stale queue rows when the list request fails', async () => {
    const get = vi.fn().mockRejectedValue(new Error('queue unavailable'))
    const wrapper = mountQueue(get)
    await flushPromises()

    expect(wrapper.find('.training-queue-view__mobile-card').exists()).toBe(false)
    expect(wrapper.text()).toContain('调度队列加载失败')
  })

  it('reports a permission error instead of a generic load failure on 403', async () => {
    const get = vi.fn().mockRejectedValue({
      response: { status: 403, data: { status: 0, code: 'training.scheduler.permission_denied', message: '权限不足' } },
    })
    const wrapper = mountQueue(get)
    await flushPromises()

    expect(wrapper.text()).toContain('没有查看调度队列的权限')
    expect(wrapper.text()).not.toContain('调度队列加载失败')
  })

  it('reports a service error when the queue backend answers 5xx', async () => {
    const get = vi.fn().mockRejectedValue({ response: { status: 503, data: { status: 0, message: 'unavailable' } } })
    const wrapper = mountQueue(get)
    await flushPromises()

    expect(wrapper.text()).toContain('调度服务暂时不可用')
  })

  it('does not request GPU capacity when the actor only holds scheduler read', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: { list: [queueRow()], counts_by_state: { waiting: 1 } },
    })
    const wrapper = mountQueue(get, ['plugin.training-core.training.scheduler.read'])
    await flushPromises()
    await openFirstEntryDetail(wrapper)

    const urls = get.mock.calls.map((call) => String(call[0]))
    expect(urls.some((url) => url.includes('cluster-capacity'))).toBe(false)
    expect(wrapper.text()).not.toContain('可见 GPU 容量暂时无法加载')
  })

  it('requests GPU capacity when the actor holds the submitter capacity permission', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: { list: [queueRow()], counts_by_state: { waiting: 1 } },
    })
    const wrapper = mountQueue(get, [
      'plugin.training-core.training.scheduler.read',
      'plugin.training-core.training.scheduler.capacity.read',
    ])
    await flushPromises()
    await openFirstEntryDetail(wrapper)

    const urls = get.mock.calls.map((call) => String(call[0]))
    expect(urls.some((url) => url.includes('cluster-capacity'))).toBe(true)
  })
})
