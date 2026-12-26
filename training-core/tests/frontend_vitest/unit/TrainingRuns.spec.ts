import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it, vi } from 'vitest'
import RunMetricPanel from '@plugin/RunMetricPanel.vue'
import TrainingRunFilters from '@plugin/components/TrainingRunFilters.vue'
import TrainingRunDetail from '@plugin/TrainingRunDetail.vue'
import TrainingRunList from '@plugin/TrainingRunList.vue'

const stubs = {
  VAlert: { template: '<aside class="alert"><slot /><slot name="append" /></aside>' },
  VAvatar: { template: '<span class="avatar"><slot /></span>' },
  VBtn: {
    inheritAttrs: false,
    props: ['loading'],
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" :disabled="loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VChip: { template: '<span><slot /></span>' },
  VCol: { template: '<div><slot /></div>' },
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: { template: '<div class="data-table"><slot name="no-data" /></div>' },
  VIcon: { template: '<i><slot /></i>' },
  VProgressLinear: { template: '<div class="progress-linear" />' },
  VPagination: {
    inheritAttrs: false,
    props: ['modelValue', 'length'],
    emits: ['update:modelValue'],
    template: '<nav class="pagination" v-bind="$attrs" />',
  },
  VList: { template: '<ul><slot /></ul>' },
  VListItem: { template: '<li><slot /><slot name="prepend" /></li>' },
  VListItemSubtitle: { template: '<small><slot /></small>' },
  VListItemTitle: { template: '<strong><slot /></strong>' },
  VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VNavigationDrawer: {
    inheritAttrs: false,
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<aside v-if="modelValue" v-bind="$attrs"><slot /></aside>',
  },
  VRow: { template: '<div><slot /></div>' },
  VSelect: {
    inheritAttrs: false,
    props: ['modelValue', 'items', 'itemTitle', 'itemValue'],
    emits: ['update:modelValue'],
    template: '<select v-bind="$attrs" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value || null)"><option value="">-</option><option v-for="item in items" :key="item[itemValue]" :value="item[itemValue]">{{ item[itemTitle] }}</option></select>',
  },
  VSpacer: { template: '<span />' },
  VSwitch: { template: '<label><slot /></label>' },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input v-bind="$attrs" :value="modelValue" />',
  },
  RunMetricPanel: { template: '<div data-test="metrics-panel" />' },
  UnifiedTimelinePanel: { template: '<div data-test="timeline-panel" />' },
  TensorBoardSessionsPanel: { template: '<div data-test="tensorboard-panel" />' },
}

const typedSelectStub = {
  inheritAttrs: false,
  props: ['modelValue', 'items', 'itemTitle', 'itemValue'],
  emits: ['update:modelValue'],
  template: '<select v-bind="$attrs" :value="String(modelValue ?? \'\')" @change="$emit(\'update:modelValue\', items[Number($event.target.value)]?.[itemValue] ?? null)"><option v-for="(item, index) in items" :key="index" :value="index">{{ item[itemTitle] }}</option></select>',
}

function createTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/runs/:runId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/experiments/:experimentId/runs', component: defineComponent({ template: '<div />' }) },
    ],
  })
}

async function mountRunList(get: ReturnType<typeof vi.fn>, post = vi.fn(), url = '/') {
  const router = createTestRouter()
  await router.push(url)
  await router.isReady()
  const wrapper = mount(TrainingRunList, {
    props: { experimentId: 'experiment-1' },
    global: {
      plugins: [router],
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { notify: vi.fn() },
      },
      stubs,
    },
  })
  await flushPromises()
  return { router, wrapper }
}

async function mountRunDetail(get: ReturnType<typeof vi.fn>, url = '/') {
  const router = createTestRouter()
  await router.push(url)
  await router.isReady()
  const wrapper = mount(TrainingRunDetail, {
    props: { runId: 'run-1' },
    global: {
      plugins: [router],
      provide: {
        httpClient: { get },
        pluginFrontendHost: { notify: vi.fn(), hasPermission: vi.fn(() => false) },
      },
      stubs,
    },
  })
  await flushPromises()
  return { router, wrapper }
}

describe('TrainingRunList', () => {
  it('restores search, filters and pagination from the URL on a fresh mount', async () => {
    const get = vi.fn(async (url: string) => url.includes('/experiments/')
      ? { id: 'experiment-1', project_id: 'project-1' }
      : { items: [], total: 121, limit: 50, offset: 50 })
    const url = '/plugins/training-core/experiments/experiment-1/runs?q=baseline&status=finished&framework=pytorch&page=2&pageSize=50&tab=runs#metrics'
    for (let refresh = 0; refresh < 2; refresh++) {
      const { wrapper } = await mountRunList(get, vi.fn(), url)
      const query = new URL(get.mock.calls.at(-1)![0], 'http://unit.test').searchParams
      expect(query.get('text')).toBe('baseline')
      expect(query.get('query')).toBe('status = "finished" and framework = "pytorch"')
      expect(query.get('limit')).toBe('50')
      expect(query.get('offset')).toBe('50')
      expect(wrapper.findComponent(TrainingRunFilters).props('status')).toBe('finished')
      expect(wrapper.text()).toContain('显示 51-100 / 121 条')
      wrapper.unmount()
    }
  })

  it('resets the page once for filter changes and restores it through browser navigation', async () => {
    const get = vi.fn(async (url: string) => url.includes('/experiments/')
      ? { id: 'experiment-1', project_id: 'project-1' }
      : { items: [], total: 121, limit: 20, offset: 0 })
    const { wrapper, router } = await mountRunList(get, vi.fn(), '/?page=2&runId=unlisted&tab=runs#metrics')
    const calls = get.mock.calls.length
    wrapper.findComponent(TrainingRunFilters).vm.$emit('update:status', 'finished')
    await flushPromises()
    expect(get.mock.calls.length).toBe(calls + 1)
    expect(router.currentRoute.value.query).toEqual({ status: 'finished', tab: 'runs' })
    expect(router.currentRoute.value.hash).toBe('#metrics')
    expect(get.mock.calls.at(-1)![0]).toContain('offset=0')
    router.back()
    await flushPromises()
    expect(router.currentRoute.value.query.page).toBe('2')
    expect(get.mock.calls.at(-1)![0]).toContain('offset=20')
    router.forward()
    await flushPromises()
    expect(wrapper.findComponent(TrainingRunFilters).props('status')).toBe('finished')
    expect(get.mock.calls.at(-1)![0]).toContain('offset=0')
    wrapper.unmount()
  })

  it('persists the page size and clears filters without losing unrelated URL state', async () => {
    const get = vi.fn(async (url: string) => url.includes('/experiments/')
      ? { id: 'experiment-1', project_id: 'project-1' }
      : { items: [], total: 121, limit: 20, offset: 0 })
    const { wrapper, router } = await mountRunList(get, vi.fn(), '/?page=2&q=baseline&framework=pytorch&tab=runs#metrics')
    wrapper.findComponent('.training-run-list__page-size').vm.$emit('update:modelValue', 50)
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ q: 'baseline', framework: 'pytorch', pageSize: '50', tab: 'runs' })
    expect(get.mock.calls.at(-1)![0]).toContain('limit=50')
    expect(get.mock.calls.at(-1)![0]).toContain('offset=0')
    wrapper.findComponent(TrainingRunFilters).vm.$emit('reset')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ pageSize: '50', tab: 'runs' })
    expect(router.currentRoute.value.hash).toBe('#metrics')
    wrapper.unmount()
  })

  it('uses defaults for ambiguous or unsupported list query values', async () => {
    const get = vi.fn(async (url: string) => url.includes('/experiments/')
      ? { id: 'experiment-1', project_id: 'project-1' }
      : { items: [], total: 0, limit: 20, offset: 0 })
    const { wrapper } = await mountRunList(get, vi.fn(), '/?page=-1&pageSize=999&status=bad&framework=pytorch&framework=yolo&q=one&q=two')
    const query = new URL(get.mock.calls.at(-1)![0], 'http://unit.test').searchParams
    expect(query.get('query') ?? '').toBe('')
    expect(query.get('text') ?? '').toBe('')
    expect(query.get('offset')).toBe('0')
    expect(query.get('limit')).toBe('20')
    wrapper.unmount()
  })

  it('resolves the new experiment project and resets its page when the route reuses the list', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/experiments/')) {
        const id = url.endsWith('experiment-2/tracking-context') ? 'experiment-2' : 'experiment-1'
        return { id, project_id: id.replace('experiment', 'project') }
      }
      const query = new URL(url, 'http://unit.test').searchParams
      return { items: [], total: 41, limit: 20, offset: Number(query.get('offset')) }
    })
    const { wrapper } = await mountRunList(get)
    wrapper.findComponent(stubs.VPagination).vm.$emit('update:modelValue', 2)
    await flushPromises()
    await wrapper.setProps({ experimentId: 'experiment-2' })
    await flushPromises()
    expect(get.mock.calls.some(([url]) => url.endsWith('/experiments/experiment-2/tracking-context'))).toBe(true)
    expect(get.mock.calls.at(-1)![0]).toContain('/projects/project-2/runs/search?')
    expect(get.mock.calls.at(-1)![0]).toContain('experiment_id=experiment-2')
    expect(get.mock.calls.at(-1)![0]).toContain('offset=0')
    wrapper.unmount()
  })

  it('ignores an earlier comparison failure after the selection changes', async () => {
    const get = vi.fn(async (url: string) => url.includes('/experiments/')
      ? { id: 'experiment-1', project_id: 'project-1' }
      : { items: ['run-1', 'run-2'].map(id => ({ id, project_id: 'project-1', experiment_id: 'experiment-1', name: id,
        status: 'finished', source: 'sdk', framework: 'pytorch', created_by_user_id: 1, tags: {} })), total: 2, limit: 20, offset: 0 })
    let reject!: (error: Error) => void
    const post = vi.fn(() => new Promise((_resolve, no) => { reject = no }))
    const { wrapper } = await mountRunList(get, post)
    await wrapper.get('.training-run-list__table thead input').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    await wrapper.findAll('.training-run-list__table tbody input')[0]!.setValue(false)
    await flushPromises()
    reject(new Error('old comparison failed'))
    await flushPromises()
    expect(wrapper.text()).not.toContain('无法加载实验记录对比，请重试')
    wrapper.unmount()
  })

  it.each([['foreign-project', 'experiment-1'], ['project-1', 'foreign-experiment']])('rejects rows outside the current project/experiment: %s/%s', async (projectId, experimentId) => {
    const get = vi.fn().mockResolvedValueOnce({ id: 'experiment-1', project_id: 'project-1' }).mockResolvedValueOnce({
      items: [{ id: 'run-1', project_id: projectId, experiment_id: experimentId, name: 'foreign-row', status: 'finished',
        source: 'sdk', framework: 'pytorch', created_by_user_id: 1, tags: {} }], total: 1, limit: 20, offset: 0,
    })
    const { wrapper } = await mountRunList(get)
    expect(wrapper.find('.alert').text()).toContain('无法加载实验记录，请稍后重试')
    expect(wrapper.text()).not.toContain('foreign-row')
    wrapper.unmount()
  })

  it('keeps a full-width run list until two different records are selected', async () => {
    const rows = ['run-1', 'run-2'].map((id, index) => ({ id, project_id: 'project-1', experiment_id: 'experiment-1', name: `venv:00000000-0000-4000-8000-00000000000${index}`, display_name: '真实训练任务', attempt_no: index + 1, status: 'finished', source: 'sdk', framework: 'pytorch', created_by_user_id: 1, tags: {} }))
    const get = vi.fn(async (url: string) => url.includes('/experiments/') ? { id: 'experiment-1', project_id: 'project-1' } : { items: rows, total: 2, limit: 20, offset: 0 })
    const post = vi.fn().mockResolvedValue({ runs: rows, params: [], tags: [], metrics: [], rankings: {} })
    const { wrapper } = await mountRunList(get, post)
    expect(wrapper.text()).toContain('真实训练任务 #1')
    expect(wrapper.text()).toContain('真实训练任务 #2')
    expect(wrapper.text()).not.toContain('venv:')
    expect(wrapper.find('.training-run-list__comparison-card').exists()).toBe(false)
    await wrapper.findAll('.training-run-list__table tbody input')[0]!.setValue(true)
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.find('.training-run-list__comparison-card').exists()).toBe(false)
    await wrapper.findAll('.training-run-list__table tbody input')[1]!.setValue(true)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.training-run-list__comparison-card').exists()).toBe(true)
    expect(wrapper.find('.training-run-list__comparison-card').text()).toContain('真实训练任务 #2')
    wrapper.unmount()
  })

  it('does not turn an invalid list response into an empty state', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ status: 1, data: { id: 'experiment-1', project_id: 'project-1' } })
      .mockResolvedValueOnce(null)
    const { wrapper } = await mountRunList(get)

    expect(wrapper.find('.alert').text()).toContain('无法加载实验记录，请稍后重试')
    expect(wrapper.text()).not.toContain('暂无实验记录')
  })

  it('keeps status and framework filters reachable and resettable from the empty state', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ status: 1, data: { id: 'experiment-1', project_id: 'project-1' } })
      .mockResolvedValue({ status: 1, data: { items: [], total: 0, limit: 20, offset: 0 } })
    const { wrapper } = await mountRunList(get)

    expect(wrapper.text()).toContain('暂无实验记录')
    const filtersBar = wrapper.findComponent(TrainingRunFilters)
    expect(filtersBar.exists()).toBe(true)
    const filters = filtersBar.findAll('select')
    expect(filters).toHaveLength(2)
    expect((filtersBar.findAllComponents(stubs.VSelect).map(field => field.props('items'))[0] as Array<{ value: string }>).map(item => item.value)).toContain('failed')
    await filters[0]!.setValue('failed')
    await flushPromises()
    expect(get.mock.calls.at(-1)![0]).toContain('query=status+%3D+%22failed%22')
    expect(wrapper.text()).toContain('没有符合当前筛选条件的记录')
    expect(wrapper.findComponent(TrainingRunFilters).exists()).toBe(true)

    expect(filtersBar.text()).toMatch(/重置|training_core\.runList\.filters\.reset/)
    filtersBar.vm.$emit('reset')
    await flushPromises()
    expect(get.mock.calls.at(-1)![0]).not.toContain('status=')
    expect(wrapper.text()).toContain('暂无实验记录')
  })

  it('keeps a real run reachable from the mobile card flow', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ status: 1, data: { id: 'experiment-1', project_id: 'project-1' } })
      .mockResolvedValueOnce({
        status: 1,
        data: {
          items: [{
            id: 'run-1', project_id: 'project-1', experiment_id: 'experiment-1',
            name: '视觉验收 Run', status: 'finished', source: 'sdk', framework: 'pytorch',
            created_by_user_id: 1, tags: { stage: 'baseline' },
            started_at: '2026-08-24T08:00:00Z', created_at: '2026-08-24T08:00:00Z',
            presentation: {
              experiment_name: 'ResNet 基线',
              datasets: [{ name: 'animals', version: 'v3' }],
              environment: { name: 'preset', version: 12 },
              latest_metric: { name: 'val_acc', value: '0.9123' },
            },
          }],
          total: 21,
          limit: 20,
          offset: 0,
        },
      })
    const { router, wrapper } = await mountRunList(get, vi.fn(), '/?q=视觉&page=2#metrics')

    expect(wrapper.find('.training-run-list__mobile-item').text()).toContain('视觉验收 Run')
    expect(wrapper.find('.training-run-list__mobile-item').text()).toContain('animals · v3')
    expect(wrapper.find('.training-run-list__mobile-item').text()).toContain('preset v12')
    expect(wrapper.find('.training-run-list__mobile-item').text()).toContain('val_acc: 0.9123')
    await wrapper.find('.training-run-list__mobile-item').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/plugins/training-core/runs/run-1')
    expect(router.currentRoute.value.query).toEqual({ q: '视觉', page: '2' })
    expect(router.currentRoute.value.hash).toBe('#metrics')
  })

  it('uses the server-side search page and preserves the server total', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ status: 1, data: { id: 'experiment-1', project_id: 'project-1' } })
      .mockResolvedValueOnce({
        status: 1,
        data: {
          items: [], total: 201, limit: 20, offset: 0,
        },
      })
    const { wrapper } = await mountRunList(get)

    expect(get.mock.calls[1][0]).toContain('/projects/project-1/runs/search?')
    expect(get.mock.calls[1][0]).toContain('limit=20')
    expect(get.mock.calls[1][0]).toContain('offset=0')
    expect(wrapper.text()).toContain('共 201 条记录')
    expect(wrapper.text()).toContain('显示 1-20 / 201 条')
    expect(wrapper.text()).not.toContain('暂无实验记录')
  })
})

describe('TrainingRunDetail', () => {
  it('returns a directly opened Run to its experiment list', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        id: 'run-1', project_id: 'project-1', experiment_id: 'experiment-1',
        name: 'Baseline', status: 'running', source: 'sdk', framework: 'pytorch',
        started_at: null, ended_at: null, params: [], tags: [], metrics_summary: [],
        artifact_refs: [], input_datasets: [], attempt: null, job: null,
      },
    })
    const { router, wrapper } = await mountRunDetail(get, '/plugins/training-core/runs/run-1?q=baseline&page=2&pageSize=50&runId=old#metrics')

    await wrapper.find('button[aria-label="返回"]').trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.path).toBe('/plugins/training-core/experiments/experiment-1/runs')
    expect(router.currentRoute.value.query).toEqual({ q: 'baseline', page: '2', pageSize: '50' })
    expect(router.currentRoute.value.hash).toBe('#metrics')
  })

  it('renders a retryable error instead of a blank run detail', async () => {
    const get = vi.fn().mockResolvedValue(null)
    const { wrapper } = await mountRunDetail(get)

    expect(wrapper.find('.alert').text()).toContain('无法加载 Run 详情，请重试')
    expect(wrapper.text()).not.toContain('未命名记录')
    expect(wrapper.find('[data-test="timeline-panel"]').exists()).toBe(false)
  })

  it('renders the typed detail payload without exposing its internal identifier', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        id: 'run-internal-id', project_id: 'project-1', experiment_id: 'experiment-1',
        name: '视觉验收 Run', status: 'finished', source: 'sdk', framework: 'pytorch',
        started_at: '2026-08-24T08:00:00Z', ended_at: '2026-08-24T08:10:00Z',
        params: [{ key: 'lr', value: '0.001', value_type: 'float', source: 'sdk' }],
        tags: [{ key: 'stage', value: 'baseline' }],
        metrics_summary: [{ name: 'loss', rank: 0, sample_count: 2, min_step: 1, max_step: 2, last_step: 2, last_value: '0.2', source: 'sdk' }],
        artifact_refs: [{
          artifact_id: 'artifact-internal-id', kind: 'checkpoint', logical_path: 'checkpoints/latest.pt',
          artifact: { name: 'latest.pt', object_key: 'checkpoints/latest.pt', size_bytes: 12, sha256: '', content_type: 'application/octet-stream', artifact_type: 'checkpoint' },
        }], input_datasets: [], attempt: null, job: null,
      },
    })
    const { wrapper } = await mountRunDetail(get)

    expect(wrapper.text()).toContain('视觉验收 Run')
    expect(wrapper.text()).toContain('lr')
    expect(wrapper.text()).toContain('SDK')
    expect(wrapper.text()).toContain('Checkpoint')
    expect(wrapper.text()).not.toContain('sdk')
    expect(wrapper.text()).not.toContain('checkpoint')
    expect(wrapper.text()).not.toContain('run-internal-id')
    expect(wrapper.find('[data-test="tensorboard-panel"]').exists()).toBe(false)
  })

  it('reloads the embedded detail when the selected Run changes', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({
        status: 1,
        data: {
          id: 'run-1', project_id: 'project-1', experiment_id: 'experiment-1',
          name: '第一个 Run', status: 'finished', source: 'sdk', framework: 'pytorch',
          started_at: null, ended_at: null, params: [], tags: [], metrics_summary: [], artifact_refs: [], input_datasets: [], attempt: null, job: null,
        },
      })
      .mockResolvedValueOnce({
        status: 1,
        data: {
          id: 'run-2', project_id: 'project-1', experiment_id: 'experiment-1',
          name: '第二个 Run', status: 'running', source: 'runner', framework: 'pytorch',
          started_at: null, ended_at: null, params: [], tags: [], metrics_summary: [], artifact_refs: [], input_datasets: [], attempt: null, job: null,
        },
      })
    const { wrapper } = await mountRunDetail(get)

    await wrapper.setProps({ runId: 'run-2', embedded: true })
    await flushPromises()

    expect(get.mock.calls[0][0]).toContain('/runs/run-1')
    expect(get.mock.calls[1][0]).toContain('/runs/run-2')
    expect(wrapper.text()).toContain('第二个 Run')
    expect(wrapper.text()).not.toContain('第一个 Run')
  })

  it('keeps the latest embedded selection when an older request resolves last', async () => {
    let resolveFirst: (value: unknown) => void = () => undefined
    let resolveSecond: (value: unknown) => void = () => undefined
    const get = vi.fn()
      .mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve }))
      .mockImplementationOnce(() => new Promise(resolve => { resolveSecond = resolve }))
    const { wrapper } = await mountRunDetail(get)

    await wrapper.setProps({ runId: 'run-2', embedded: true })
    resolveSecond({
      status: 1,
      data: {
        id: 'run-2', project_id: 'project-1', experiment_id: 'experiment-1',
        name: '当前 Run', status: 'running', source: 'runner', framework: 'pytorch',
        started_at: null, ended_at: null, params: [], tags: [], metrics_summary: [], artifact_refs: [], input_datasets: [], attempt: null, job: null,
      },
    })
    await flushPromises()
    resolveFirst({
      status: 1,
      data: {
        id: 'run-1', project_id: 'project-1', experiment_id: 'experiment-1',
        name: '过期 Run', status: 'finished', source: 'sdk', framework: 'pytorch',
        started_at: null, ended_at: null, params: [], tags: [], metrics_summary: [], artifact_refs: [], input_datasets: [], attempt: null, job: null,
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('当前 Run')
    expect(wrapper.text()).not.toContain('过期 Run')
  })

  it('shows explicit empty hints for params, tags and resources without duplicating the metrics empty state', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        id: 'run-1', project_id: 'project-1', experiment_id: 'experiment-1',
        name: 'Empty Run', status: 'running', source: 'sdk', framework: 'pytorch',
        started_at: null, ended_at: null, params: [], tags: [], metrics_summary: [],
        artifact_refs: [], input_datasets: [], attempt: null, job: null,
      },
    })
    const { wrapper } = await mountRunDetail(get)

    expect(wrapper.find('[data-test="metrics-panel"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无指标数据')
    expect(wrapper.text()).toContain('暂无参数')
    expect(wrapper.text()).toContain('暂无标签')
    expect(wrapper.text()).toContain('未关联产物')
    expect(wrapper.text()).toContain('未关联输入数据集')
    expect(wrapper.find('.training-run-detail__layout').exists()).toBe(true)
    expect(wrapper.find('.training-run-detail__main').exists()).toBe(true)
    expect(wrapper.find('.training-run-detail__side').exists()).toBe(true)
  })
})

describe('RunMetricPanel', () => {
  it('shows a retryable error for an invalid metric-name response', async () => {
    const get = vi.fn().mockResolvedValue(null)
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs,
      },
    })
    await flushPromises()

    expect(wrapper.find('.alert').text()).toContain('无法加载指标数据，请重试')
    expect(wrapper.text()).not.toContain('暂无指标数据')
    wrapper.unmount()
  })

  it('toggles smooth rendering cleanly via reactive computed chart options', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/metric-names')) {
        return {
          status: 1,
          data: { run_id: 'run-1', names: [{ name: 'loss', rank: 0, source: 'runner' }] },
        }
      }
      return {
        status: 1,
        data: {
          run_id: 'run-1',
          series: [
            { name: 'loss', rank: 0, source: 'runner', points: [{ step: 1, value: '0.42' }] },
          ],
        },
      }
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          VSwitch: {
            props: ['modelValue'],
            emits: ['update:modelValue'],
            template: '<input type="checkbox" data-test="smooth-switch" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />',
          },
          PluginChart: {
            props: ['option'],
            template: '<div data-test="metric-chart" :data-smooth="String(Boolean(option?.series?.[0]?.smooth))" />',
          },
        },
      },
    })
    await flushPromises()

    expect(wrapper.get('[data-test="metric-chart"]').attributes('data-smooth')).toBe('false')
    await wrapper.get('[data-test="metric-smooth-switch"]').setValue(true)
    await flushPromises()
    expect(wrapper.get('[data-test="metric-chart"]').attributes('data-smooth')).toBe('true')
    wrapper.unmount()
  })

  it('shows a single empty state without filter controls when the run has no metrics', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: { run_id: 'run-1', names: [] },
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs,
      },
    })
    await flushPromises()

    expect(get).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-test="run-metric-empty"]').exists()).toBe(true)
    expect(wrapper.text().split('暂无指标数据')).toHaveLength(2)
    expect(wrapper.text()).toContain('SDK 上报或框架解析的指标会显示在这里')
    expect(wrapper.findAll('select')).toHaveLength(0)
    expect(wrapper.findComponent(stubs.VSwitch).exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders all metrics in a multi-chart grid, filters by rank/search/group and toggles columns & expand', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/metric-names')) {
        return {
          status: 1,
          data: {
            run_id: 'run-1',
            names: [
              { name: 'train/loss', rank: 0, source: 'sdk' },
              { name: 'train/loss', rank: 1, source: 'sdk' },
              { name: 'val/acc', rank: 0, source: 'sdk' },
            ],
          },
        }
      }
      const query = new URL(url, 'http://unit.test').searchParams
      const rank = query.get('rank')
      const allSeries = [
        { name: 'train/loss', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.8' }, { step: 2, value: '0.5' }] },
        { name: 'train/loss', rank: 1, source: 'sdk', points: [{ step: 1, value: '0.7' }, { step: 2, value: '0.4' }] },
        { name: 'val/acc', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.6' }, { step: 2, value: '0.9' }] },
      ]
      const filtered = rank === null ? allSeries : allSeries.filter(s => s.rank === Number(rank))
      return {
        status: 1,
        data: { run_id: 'run-1', series: filtered },
      }
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          VSelect: typedSelectStub,
          VTextField: {
            inheritAttrs: false,
            props: ['modelValue'],
            emits: ['update:modelValue'],
            template: '<input v-bind="$attrs" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
          },
          PluginChart: { props: ['option', 'height'], template: '<div data-test="metric-chart" :data-height="height" />' },
        },
      },
    })
    await flushPromises()

    // Shows both metrics simultaneously in the grid without passing a single name param
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(2)
    expect(wrapper.find('[data-test="metric-card-train/loss"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="metric-card-val/acc"]').exists()).toBe(true)

    const rankSelect = wrapper.get('[data-test="run-metric-rank"]')
    expect(rankSelect.findAll('option').map(option => option.text())).toEqual(['全部', '0', '1'])
    const metricCalls = () => get.mock.calls.map(([url]) => url as string).filter(url => url.includes('/metrics'))
    expect(metricCalls()[0]).not.toContain('name=')
    expect(metricCalls()[0]).not.toContain('rank=')
    expect(metricCalls().every(url => !url.includes('source='))).toBe(true)

    // Group prefix pills filter charts
    await wrapper.get('[data-test="metric-group-val"]').trigger('click')
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(1)
    expect(wrapper.find('[data-test="metric-card-val/acc"]').exists()).toBe(true)

    await wrapper.get('[data-test="metric-group-all"]').trigger('click')
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(2)

    // Search filters charts
    await wrapper.get('[data-test="metric-search"]').setValue('loss')
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(1)
    expect(wrapper.find('[data-test="metric-card-train/loss"]').exists()).toBe(true)
    await wrapper.get('[data-test="metric-search"]').setValue('')
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(2)

    // Column switcher updates grid column class
    await wrapper.get('[data-test="metric-cols-3"]').trigger('click')
    expect(wrapper.get('[data-test="metric-chart-grid"]').classes()).toContain('metric-chart-grid__container--cols-3')

    // Expand toggles full-width taller chart
    await wrapper.get('[data-test="metric-expand-train/loss"]').trigger('click')
    expect(wrapper.get('[data-test="metric-card-train/loss"]').classes()).toContain('metric-chart-grid__card--expanded')

    // Rank filter requests server-side rank slice
    await rankSelect.setValue('2')
    await flushPromises()
    expect(metricCalls().at(-1)).toContain('rank=1')
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('0.4000')
    wrapper.unmount()
  })

  it('hides the rank filter and labels the source when a metric only has one series', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/metric-names')) {
        return {
          status: 1,
          data: { run_id: 'run-1', names: [{ name: 'loss', rank: 0, source: 'runner' }] },
        }
      }
      return {
        status: 1,
        data: { run_id: 'run-1', series: [{ name: 'loss', rank: 0, source: 'runner', points: [{ step: 1, value: '0.25' }] }] },
      }
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          PluginChart: { props: ['option'], template: '<div data-test="metric-chart" />' },
        },
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-test="run-metric-rank"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('loss · Runner')
    expect(wrapper.text()).toContain('0.2500')
    wrapper.unmount()
  })

  it('keeps the latest run series when an earlier request resolves last', async () => {
    let resolveRun1: (value: unknown) => void = () => undefined
    const run1Response = new Promise((resolve) => { resolveRun1 = resolve })
    const get = vi.fn(async (url: string) => {
      if (url.includes('/metric-names')) {
        const runId = url.includes('run-2') ? 'run-2' : 'run-1'
        return {
          status: 1,
          data: {
            run_id: runId,
            names: [{ name: 'loss', rank: 0, source: 'sdk' }],
          },
        }
      }
      if (url.includes('run-1')) return run1Response
      return {
        status: 1,
        data: { run_id: 'run-2', series: [{ name: 'loss', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.9' }] }] },
      }
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          PluginChart: { props: ['option'], template: '<div data-test="metric-chart" />' },
        },
      },
    })
    await flushPromises()

    await wrapper.setProps({ runId: 'run-2' })
    await flushPromises()
    expect(wrapper.text()).toContain('0.9000')

    resolveRun1({
      status: 1,
      data: { run_id: 'run-1', series: [{ name: 'loss', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.1' }] }] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('0.9000')
    expect(wrapper.text()).not.toContain('0.1000')
    expect(wrapper.find('[data-test="metric-chart"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('retries metric loading after an initial failure and recovers', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({
        status: 1,
        data: { run_id: 'run-1', names: [{ name: 'loss', rank: 0, source: 'sdk' }] },
      })
      .mockResolvedValueOnce({
        status: 1,
        data: {
          run_id: 'run-1',
          series: [{ name: 'loss', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.42' }] }],
        },
      })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          PluginChart: { props: ['option'], template: '<div data-test="metric-chart" />' },
        },
      },
    })
    await flushPromises()
    expect(wrapper.find('.alert').text()).toContain('无法加载指标数据，请重试')
    expect(wrapper.find('[data-test="run-metric-empty"]').exists()).toBe(false)

    await wrapper.get('.alert button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.alert').exists()).toBe(false)
    expect(wrapper.find('[data-test="run-metric-grid"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="metric-chart"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('0.4200')
    wrapper.unmount()
  })

  it('shows source-specific legend and chart names for multi-source metrics without source filtering', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/metric-names')) {
        return {
          status: 1,
          data: {
            run_id: 'run-1',
            names: [
              { name: 'loss', rank: 0, source: 'sdk' },
              { name: 'loss', rank: 0, source: 'runner' },
            ],
          },
        }
      }
      return {
        status: 1,
        data: {
          run_id: 'run-1',
          series: [
            { name: 'loss', rank: 0, source: 'runner', points: [{ step: 1, value: '0.5' }] },
            { name: 'loss', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.4' }] },
          ],
        },
      }
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          PluginChart: {
            props: ['option'],
            template: '<div data-test="metric-chart" :data-series="(option?.series || []).map(s => s.name).join(\'|\')" />',
          },
        },
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-test="run-metric-rank"]').exists()).toBe(false)
    const metricCalls = get.mock.calls.map(([url]) => url as string).filter(url => url.includes('/metrics'))
    expect(metricCalls.every(url => !url.includes('source='))).toBe(true)
    expect(wrapper.text()).toContain('loss · Runner')
    expect(wrapper.text()).toContain('0.5000')
    expect(wrapper.text()).toContain('0.4000')
    expect(wrapper.get('[data-test="metric-chart"]').attributes('data-series')).toBe('loss · Runner|loss')
    wrapper.unmount()
  })

  it('keeps rank filter reachable and never presents another rank on a failed rank switch', async () => {
    let failRank1 = false
    const get = vi.fn(async (url: string) => {
      if (url.includes('/metric-names')) {
        return {
          status: 1,
          data: {
            run_id: 'run-1',
            names: [
              { name: 'loss', rank: 0, source: 'sdk' },
              { name: 'loss', rank: 1, source: 'sdk' },
            ],
          },
        }
      }
      const rank = new URL(url, 'http://unit.test').searchParams.get('rank')
      if (rank === '1') {
        if (failRank1) return null
        return { status: 1, data: { run_id: 'run-1', series: [] } }
      }
      return {
        status: 1,
        data: { run_id: 'run-1', series: [{ name: 'loss', rank: 0, source: 'sdk', points: [{ step: 1, value: '0.42' }] }] },
      }
    })
    const wrapper = mount(RunMetricPanel, {
      props: { runId: 'run-1' },
      global: {
        provide: {
          httpClient: { get },
          pluginFrontendHost: { notify: vi.fn() },
        },
        stubs: {
          ...stubs,
          VSelect: typedSelectStub,
          PluginChart: { props: ['option'], template: '<div data-test="metric-chart" />' },
        },
      },
    })
    await flushPromises()
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(1)

    // Selecting rank=1 with empty series keeps rank selector mounted so user can recover
    await wrapper.get('[data-test="run-metric-rank"]').setValue('2')
    await flushPromises()
    expect(wrapper.find('[data-test="run-metric-rank"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="metric-filter-empty"]').exists()).toBe(true)

    // Switch back to all ranks
    await wrapper.get('[data-test="run-metric-rank"]').setValue('0')
    await flushPromises()
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(1)

    // A prior rank is not evidence for the newly selected rank.
    failRank1 = true
    await wrapper.get('[data-test="run-metric-rank"]').setValue('2')
    await flushPromises()
    expect(wrapper.find('.alert').text()).toContain('无法加载指标数据，请重试')
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(0)
    expect(wrapper.find('[data-test="run-metric-rank"]').exists()).toBe(true)
    await wrapper.get('[data-test="run-metric-rank"]').setValue('0')
    await flushPromises()
    expect(wrapper.findAll('[data-test="metric-chart"]')).toHaveLength(1)
    expect(wrapper.find('.alert').exists()).toBe(false)
    wrapper.unmount()
  })
})
