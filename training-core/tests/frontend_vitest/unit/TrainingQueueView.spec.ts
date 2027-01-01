import { flushPromises, mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import TrainingQueueView from '@plugin/TrainingQueueView.vue'

const stubs = {
  QueueJobLiveDetails: true,
  VAlert: { template: '<aside v-bind="$attrs"><slot /><slot name="append" /></aside>' },
  VBtn: {
    inheritAttrs: false,
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" @click="$emit(\'click\', $event)"><slot /></button>',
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
    job_id: '77777777-7777-4777-8777-777777777777',
    can_open_job_detail: true,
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

function mountQueue(get: ReturnType<typeof vi.fn>, permissions?: string[], router?: Router, post = vi.fn()) {
  const hasPermission = permissions
    ? vi.fn((code: string) => permissions.includes(code))
    : vi.fn(() => true)
  return mount(TrainingQueueView, {
    global: {
      plugins: router ? [router] : [],
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { hasPermission, notify: vi.fn() },
      },
      stubs: router ? stubs : { ...stubs, RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' } },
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
    expect(card.text()).not.toContain('77777777-7777-4777-8777-777777777777')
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
      'plugin.training-core.job.read',
    ])
    await flushPromises()
    await openFirstEntryDetail(wrapper)

    const urls = get.mock.calls.map((call) => String(call[0]))
    expect(urls.some((url) => url.includes('cluster-capacity'))).toBe(true)
  })
})

describe('queue exact GPU & reliable-exit display', () => {
  it('uses shared model fields for list and detail without showing zero GB/card', async () => {
    const requested = {kind:'gpu',count:1,vendor:'NVIDIA',model:'Tesla P4',min_memory_gb:0}
    const get = vi.fn().mockImplementation((url: string) => {
      if (url.includes('cluster-capacity')) return Promise.resolve({status:1,data:{total_gpus_by_vendor:{NVIDIA:1},free_gpus_by_vendor:{NVIDIA:0},by_node:[{devices:[{vendor:'NVIDIA',model:'Tesla P4',busy:true}]}]}})
      if (url.includes('/timeline')) return Promise.resolve({status:1,data:{timeline:[]}})
      if (url.includes('/jobs/')) return Promise.resolve({status:1,data:{id:'77777777-7777-4777-8777-777777777777',gpu_request:requested}})
      return Promise.resolve({status:1,data:{list:[{...queueRow(),gpu_request:requested}]}})
    })
    const wrapper=mountQueue(get)
    await flushPromises()
    expect(wrapper.find('.training-queue-view__mobile-card').text()).toContain('1 × Tesla P4')
    expect(wrapper.text()).not.toContain('0 GB')
    await openFirstEntryDetail(wrapper)
    expect(wrapper.text()).toContain('1 × Tesla P4')
    expect(wrapper.text()).not.toContain('1 × NVIDIA')
    wrapper.unmount()
  })
  it('counts exited/released training as finalizing and only the next task as initializing', async () => {
    const items=[{...queueRow(),job_name:'CIFAR 4',state:'dispatched',execution_phase:'finalizing',compute_released:true,unscheduled_reason:'资源已分配，正在初始化运行环境'},
      {...queueRow(),job_id:'banking',entry_id:'banking-entry',job_name:'BANKING77',state:'allocating',execution_phase:'initializing'}]
    const wrapper=mountQueue(vi.fn().mockResolvedValue({status:1,data:{list:items}}))
    await flushPromises()
    expect(wrapper.get('.training-queue-view__metric--finalizing strong').text()).toBe('1')
    expect(wrapper.get('.training-queue-view__metric--preparing strong').text()).toBe('1')
    expect(wrapper.get('.training-queue-view__metric--running strong').text()).toBe('0')
    const first=wrapper.findAll('.training-queue-view__mobile-card')[0]
    expect(first.text()).toContain('收尾中')
    expect(first.text()).toContain('计算资源已释放')
    expect(first.text()).not.toContain('初始化运行环境')
    wrapper.unmount()
  })
})

describe('permission-gated queue job links', () => {
  const jobId = '22572299-67e1-4e78-81ed-b06300025137'
  const jobReadPermission = 'plugin.training-core.job.read'
  it('opens the actual job detail route using the clickable authorized task name, not the queue drawer', async () => {
    const router = createRouter({history:createMemoryHistory(),routes:[{path:'/',component:{template:'<div />'}},{path:'/plugins/training-core/jobs/:jobId',component:{template:'<div />'}}]})
    await router.push('/')
    const row={...queueRow(),job_id:jobId,can_open_job_detail:true,job_name:'授权训练任务'}
    const get=vi.fn().mockResolvedValue({status:1,data:{list:[row]}})
    const wrapper=mountQueue(get,[jobReadPermission],router)
    await flushPromises()
    const link=wrapper.get('.training-queue-view__mobile-card a')
    expect(link.attributes('href')).toBe(`/plugins/training-core/jobs/${jobId}`)
    expect(link.text()).toBe('授权训练任务')
    await link.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe(`/plugins/training-core/jobs/${jobId}`)
    expect(wrapper.find('.training-queue-view__mobile-inline-detail').exists()).toBe(false)
    expect(get).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
  it.each([
    [false,[jobReadPermission],jobId], [undefined,[jobReadPermission],jobId],
    [true,['plugin.training-core.training.scheduler.read'],jobId], ['true',[jobReadPermission],jobId],
    [true,[jobReadPermission],'../../settings'],
  ])('denies missing/false/malformed capability, no permission, or invalid route ID and still permits snapshot drawer', async (capability, permissions, id) => {
    const row={...queueRow(),job_id:id,can_open_job_detail:capability,job_name:'普通任务名'}
    const get=vi.fn().mockResolvedValue({status:1,data:{list:[row]}})
    const wrapper=mountQueue(get,permissions as string[])
    await flushPromises()
    expect(wrapper.find('.training-queue-view__mobile-card a').exists()).toBe(false)
    expect(wrapper.find('.training-queue-view__mobile-card').text()).not.toContain('普通任务名')
    expect(wrapper.find('.training-queue-view__mobile-card').text()).toContain('训练任务')
    await openFirstEntryDetail(wrapper)
    expect(get.mock.calls.some(call=>String(call[0]).includes('/jobs/'))).toBe(false)
    expect(wrapper.find('.training-queue-view__mobile-inline-detail').exists()).toBe(false)
    wrapper.unmount()
  })
})


describe('TrainingQueueView priority operation fence', () => {
  const button = (wrapper: VueWrapper, text: string) =>
    wrapper.findAll('button').find(node => node.text().trim() === text)

  const queueGet = (state: () => string) => vi.fn(async (url: string) => {
    const row = { ...queueRow(), state: state() }
    if (url.endsWith('/jobs/' + row.job_id)) return { status: 1, data: { id: row.job_id, state: row.state, priority: row.priority } }
    if (url.endsWith('/timeline')) return { status: 1, data: { timeline: [] } }
    return { status: 1, data: { list: [row], counts_by_state: { [row.state]: 1 } } }
  })
  const mutationCalls = (post: ReturnType<typeof vi.fn>) =>
    post.mock.calls.filter(call => /\/(priority|requeue|cancel)$/.test(String(call[0])))

  it.each(['waiting', 'allocating', 'ready', 'dispatched'] as const)(
    'shows priority only for waiting, preserves requeue and cancel for %s',
    async (state) => {
      const get = queueGet(() => state)
      const post = vi.fn().mockResolvedValue({ status: 1, data: {} })
      const wrapper = mountQueue(get, undefined, undefined, post)
      await flushPromises()
      await openFirstEntryDetail(wrapper)
      expect(Boolean(button(wrapper, '调整优先级'))).toBe(state === 'waiting')
      expect(Boolean(button(wrapper, '重入队'))).toBe(true)
      expect(Boolean(button(wrapper, '取消排队'))).toBe(true)
      if (state === 'waiting') {
        await button(wrapper, '调整优先级')!.trigger('click')
        await flushPromises()
        await button(wrapper, '更新优先级')!.trigger('click')
        await flushPromises()
        expect(mutationCalls(post)).toHaveLength(1)
        expect(String(mutationCalls(post)[0][0])).toContain('/priority')
        expect(mutationCalls(post)[0][1]).toEqual({ priority: 4 })
      } else {
        expect(mutationCalls(post)).toHaveLength(0)
      }
      wrapper.unmount()
    },
  )

  it('rechecks the latest queue row before submitting a previously opened priority dialog', async () => {
    let state = 'waiting'
    const get = queueGet(() => state)
    const post = vi.fn().mockResolvedValue({ status: 1, data: {} })
    const wrapper = mountQueue(get, undefined, undefined, post)
    await flushPromises()
    await openFirstEntryDetail(wrapper)
    await button(wrapper, '调整优先级')!.trigger('click')
    await flushPromises()
    expect(button(wrapper, '更新优先级')).toBeTruthy()
    state = 'allocating'
    await button(wrapper, '刷新')!.trigger('click')
    await flushPromises()
    await button(wrapper, '更新优先级')!.trigger('click')
    await flushPromises()
    expect(mutationCalls(post)).toHaveLength(0)
    expect(button(wrapper, '调整优先级')).toBeUndefined()
    expect(button(wrapper, '重入队')).toBeTruthy()
    expect(button(wrapper, '取消排队')).toBeTruthy()
    wrapper.unmount()
  })

  it('does not expose queue priority to a read-only user even for waiting rows', async () => {
    const get = queueGet(() => 'waiting')
    const post = vi.fn()
    const wrapper = mountQueue(get, ['plugin.training-core.training.scheduler.read', 'plugin.training-core.job.read'], undefined, post)
    await flushPromises()
    await openFirstEntryDetail(wrapper)
    expect(button(wrapper, '调整优先级')).toBeUndefined()
    expect(button(wrapper, '重入队')).toBeUndefined()
    expect(button(wrapper, '取消排队')).toBeUndefined()
    expect(mutationCalls(post)).toHaveLength(0)
    wrapper.unmount()
  })
})
