import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import CvatImportRuns from '@plugin/CvatImportRuns.vue'
import CvatImportRunTable from '@plugin/components/CvatImportRunTable.vue'

const vuetifyMocks = vi.hoisted(() => ({
  useDisplay: () => ({ width: { value: 1280 } }),
  // 插件 UI 模块会间接引入宿主代码编辑器，编辑器读取主题时调用 useTheme。
  // 该测试不关心主题，返回一个稳定的明暗状态即可。
  useTheme: () => ({ global: { current: { value: { dark: false } }, name: { value: 'light' } } }),
  // 宿主 vuetify 插件实例在导入链上会调用 createVuetify，这里给出最小桩。
  createVuetify: () => {
    const name = { value: 'light' }
    return { install: () => undefined, theme: { global: { name }, change: (next: string) => { name.value = next } } }
  },
}))

vi.mock('vuetify', () => vuetifyMocks)

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  CvatImportRunSummaryPanel: {
    name: 'CvatImportRunSummaryPanel',
    props: ['run', 'projectId'],
    emits: ['close'],
    template: '<div data-testid="cvat-run-summary-panel"><a data-testid="detail-link" :href="`/details/${run.id}`">详情</a><slot /></div>',
  },
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VBtn: {
    inheritAttrs: false,
    props: ['to'],
    template: '<a v-if="to" v-bind="$attrs" :href="to"><slot /></a><button v-else v-bind="$attrs"><slot /></button>',
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VCardItem: passThrough,
  VChip: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: {
    props: ['items'],
    template: `
      <section>
        <article v-for="item in items" :key="item.id">
          <strong>{{ item.dataset_name }}</strong>
          <slot name="item.source_name_snapshot" :item="item" />
          <slot name="item.template_id" :item="item" />
          <slot name="item.status" :item="item" />
          <slot name="item.progress" :item="item" />
          <slot name="item.created_at" :item="item" />
          <slot name="item.actions" :item="item" />
        </article>
      </section>
    `,
  },
  VIcon: { template: '<i aria-hidden="true" />' },
  VNavigationDrawer: passThrough,
  VBottomSheet: passThrough,
  VProgressLinear: passThrough,
  VSelect: passThrough,
  VSheet: passThrough,
  VSkeletonLoader: { template: '<div aria-label="加载中" />' },
  VSpacer: { template: '<span />' },
  VTextField: { name: 'VTextField', props: ['modelValue'], emits: ['update:modelValue'], template: '<input :value="modelValue" />' },
}

function mountRuns(
  items: unknown,
  permissions = ['plugin.training-cvat.import.read', 'plugin.training-cvat.import.write'],
  router?: Router,
  embedded = false,
) {
  return mount(CvatImportRuns, {
    props: { embedded, projectId: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb' },
    global: {
      plugins: router ? [router] : [],
      provide: {
        httpClient: {
          get: vi.fn(async () => ({ items: Array.isArray(items)
            ? items.map(item => ({ project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', ...item }))
            : items })),
          post: vi.fn(async () => null),
        },
        pluginFrontendHost: {
          notify: vi.fn(),
          hasPermission: (permission: string | string[]) => Array.isArray(permission)
            ? permission.every(item => permissions.includes(item))
            : permissions.includes(permission),
        },
      },
      stubs,
    },
  })
}

describe('CvatImportRuns', () => {
  it('数据集页显示导入进度，完成后通知列表刷新', async () => {
    const run = { id: '94802e79-a693-4351-9603-b4a8975eaca1', source_kind: 'task', source_id: 19,
      source_name_snapshot: '道路标注', dataset_name: '道路数据集', template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1', status: 'importing', progress: 64 }
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const wrapper = mountRuns([run], undefined, undefined, true)
    await flushPromises()
    expect(wrapper.get('[data-testid="dataset-import-progress"]').text()).toContain('64%')
    expect(wrapper.text()).toContain('道路数据集')
    run.status = 'completed'
    run.progress = 100
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(wrapper.emitted('completed')).toHaveLength(1)
    expect(wrapper.find('[data-testid="dataset-import-progress"]').exists()).toBe(false)
    wrapper.unmount()
    vi.useRealTimers()
  })

  it('刷新后保留最近一次失败原因，不重复展示历史失败', async () => {
    const run = { id: '94802e79-a693-4351-9603-b4a8975eaca1', source_kind: 'task', source_id: 47,
      source_name_snapshot: 'CVAT task 47', dataset_name: '专项训练2', template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1', status: 'failed', progress: 45, error_summary: '图片缺少匹配标签: labels/train/frame_000509.txt' }
    const wrapper = mountRuns([run, { ...run, id: 'ee2f3ae4-e2dc-42c4-8844-2daa43bc1c71', dataset_name: '旧任务' }], undefined, undefined, true)
    await flushPromises()
    expect(wrapper.text()).toContain('专项训练2')
    expect(wrapper.text()).toContain('frame_000509.txt')
    expect(wrapper.text()).not.toContain('旧任务')
    wrapper.unmount()
  })

  it('新任务进行中也显示最新未解决的失败及明确详情入口，重试成功后不展示旧错误', async () => {
    const failed = { id: '94802e79-a693-4351-9603-b4a8975eaca1', source_kind: 'task', source_id: 47,
      source_name_snapshot: 'CVAT task 47', dataset_name: '专项训练2', template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1', status: 'failed', progress: 45, error_summary: 'CVAT 导出失败' }
    const running = { ...failed, id: 'ee2f3ae4-e2dc-42c4-8844-2daa43bc1c71', dataset_name: '新项目数据', status: 'importing', progress: 64 }
    const wrapper = mountRuns([running, failed], undefined, undefined, true)
    await flushPromises()
    expect(wrapper.text()).toContain('64%')
    expect(wrapper.text()).toContain('CVAT 导出失败')
    expect(wrapper.findAll('a').some(link => link.text() === '查看原因并处理' && link.attributes('href')?.endsWith(failed.id))).toBe(true)
    wrapper.unmount()
    const retry = mountRuns([{ ...running, dataset_name: failed.dataset_name, status: 'completed', progress: 100 }, failed], undefined, undefined, true)
    await flushPromises()
    expect(retry.find('[data-testid="dataset-import-progress"]').exists()).toBe(false)
    retry.unmount()
  })

  it('运行中转为失败时保留进度，切换项目后清除旧任务', async () => {
    const run = { id: '94802e79-a693-4351-9603-b4a8975eaca1', source_kind: 'task', source_id: 19,
      source_name_snapshot: '道路标注', dataset_name: '道路数据集', template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1', status: 'waiting_cvat', progress: 30 }
    const wrapper = mountRuns([run], undefined, undefined, true)
    await flushPromises()
    run.status = 'failed'
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('导入失败')
    expect(wrapper.text()).toContain('30%')
    expect(wrapper.emitted('completed')).toBeUndefined()
    await wrapper.setProps({ projectId: '34c03559-588b-47bc-9bbc-f33e6cacb108' })
    await flushPromises()
    expect(wrapper.text()).not.toContain('道路数据集')
    wrapper.unmount()
  })

  it('URL恢复筛选/页长/详情，并在关闭和后退后恢复原详情', async () => {
    const path = '/plugins/training-cvat/projects/90fd3c0f-a3cb-41da-b07c-25e0e06629bb/imports'
    const id = '94802e79-a693-4351-9603-b4a8975eaca1'
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path, component: { render: () => null } }] })
    await router.push(path + '?status=failed&pageSize=25&run=' + id)
    await router.isReady()
    const wrapper = mountRuns([{ id, source_kind: 'task', source_id: 19, source_name_snapshot: '道路标注',
      dataset_name: '道路数据集', template_id: 'ultralytics-yolo-detect', requested_version: 'v1', status: 'failed', progress: 64 }], undefined, router)
    await flushPromises()
    expect(wrapper.getComponent(CvatImportRunTable).props('pageSize')).toBe(25)
    expect(wrapper.get('[data-testid="detail-link"]').attributes('href')).toBe('/details/' + id)
    wrapper.getComponent({ name: 'CvatImportRunSummaryPanel' }).vm.$emit('close')
    await flushPromises()
    expect(router.currentRoute.value.query.run).toBeUndefined()
    router.back()
    await flushPromises()
    expect(wrapper.get('[data-testid="detail-link"]').attributes('href')).toBe('/details/' + id)
    wrapper.unmount()
  })

  it('清空搜索的null值可恢复列表，并支持显示的模板名称', async () => {
    const wrapper = mountRuns([{ id: '94802e79-a693-4351-9603-b4a8975eaca1',
      source_kind: 'task', source_id: 19, source_name_snapshot: '道路标注', dataset_name: '道路数据集',
      template_id: 'ultralytics-yolo-detect', requested_version: 'v1', status: 'failed', progress: 64 }])
    await flushPromises()
    const field = wrapper.getComponent({ name: 'VTextField' })
    field.vm.$emit('update:modelValue', '无匹配')
    await flushPromises()
    expect(wrapper.getComponent(CvatImportRunTable).props('items')).toHaveLength(0)
    expect(wrapper.text()).toContain('没有匹配的导入记录')
    field.vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(wrapper.getComponent(CvatImportRunTable).props('items')).toHaveLength(1)
    field.vm.$emit('update:modelValue', '检测')
    await flushPromises()
    expect(wrapper.getComponent(CvatImportRunTable).props('items')).toHaveLength(1)
    wrapper.unmount()
  })

  it('turns the empty state into a clear start action', async () => {
    const wrapper = mountRuns([])

    await flushPromises()

    expect(wrapper.text()).toContain('还没有导入记录')
    expect(wrapper.text()).toContain('从 CVAT 导入第一个数据集')
  })

  it('keeps the empty state truthful for a read-only import observer', async () => {
    const wrapper = mountRuns([], ['plugin.training-cvat.import.read'])

    await flushPromises()

    expect(wrapper.text()).toContain('你可以查看导入记录，但没有新建导入的权限')
    expect(wrapper.findAll('a').some(link => link.attributes('href')?.includes('/imports/new'))).toBe(false)
  })

  it('does not turn a malformed list response into an empty state', async () => {
    const wrapper = mountRuns('malformed-response')

    await flushPromises()

    expect(wrapper.text()).toContain('无法读取导入记录')
    expect(wrapper.text()).not.toContain('还没有导入记录')
    expect(wrapper.find('.cvat-runs__metrics').exists()).toBe(false)
    expect(wrapper.findComponent(CvatImportRunTable).exists()).toBe(false)
  })

  it('uses user-facing status and source wording instead of backend enums', async () => {
    const wrapper = mountRuns([{
      id: 'b7e6a5f4-0c1d-4e2f-9a3b-5c6d7e8f9a0b',
      source_kind: 'task',
      source_id: 19,
      source_name_snapshot: '路面裂缝标注',
      dataset_name: '道路缺陷',
      template_id: 'ultralytics-yolo-detection',
      requested_version: 'v1',
      status: 'failed',
      progress: 64,
      error_summary: 'CVAT 导出链接已过期',
      created_at: '2026-07-13T08:00:00Z',
    }])

    await flushPromises()

    expect(wrapper.text()).toContain('导入失败')
    expect(wrapper.text()).toContain('CVAT Task · 路面裂缝标注')
    expect(wrapper.text()).toContain('查看原因并处理')
    expect(wrapper.text()).not.toContain('failed')
  })

  it('keeps the drawer detail link bound to the currently selected run', async () => {
    const wrapper = mountRuns([
      {
        id: '94802e79-a693-4351-9603-b4a8975eaca1',
        source_kind: 'task',
        source_id: 19,
        source_name_snapshot: '排队任务',
        dataset_name: '排队数据集',
        template_id: 'ultralytics-yolo-detect',
        requested_version: 'v1',
        status: 'queued',
        progress: 0,
        created_at: '2026-07-13T08:00:00Z',
      },
      {
        id: 'c0d1e2f3-a4b5-4678-9012-abcdef123414',
        source_kind: 'task',
        source_id: 20,
        source_name_snapshot: '失败任务',
        dataset_name: '失败数据集',
        template_id: 'ultralytics-yolo-detect',
        requested_version: 'v1',
        status: 'failed',
        progress: 64,
        error_summary: 'CVAT 导出链接已过期',
        created_at: '2026-07-13T08:00:00Z',
      },
    ])

    await flushPromises()
    const failureButton = wrapper.findAll('button').find(button => button.text().includes('查看原因并处理'))
    expect(failureButton).toBeDefined()
    await failureButton?.trigger('click')

    expect(wrapper.get('[data-testid="detail-link"]').attributes('href')).toBe('/details/c0d1e2f3-a4b5-4678-9012-abcdef123414')
  })
})
