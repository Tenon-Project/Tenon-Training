import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import CvatImportDetail from '../../../frontend/CvatImportDetail.vue'

const routerMocks = vi.hoisted(() => ({
  replace: vi.fn(),
  query: {} as Record<string, string>,
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: routerMocks.query }),
  useRouter: () => ({ replace: routerMocks.replace }),
}))

vi.mock('vuetify', () => ({
  useDisplay: () => ({ width: { value: 1440 } }),
}))

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  CvatImportLifecycle: { template: '<div data-testid="cvat-lifecycle"><slot /></div>' },
  CvatImportRunFacts: { template: '<div data-testid="cvat-run-facts"><slot /></div>' },
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VAvatar: passThrough,
  VBtn: {
    inheritAttrs: false,
    props: ['to'],
    emits: ['click'],
    template: '<a v-if="to" v-bind="$attrs" :href="to"><slot /></a><button v-else v-bind="$attrs" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardItem: passThrough,
  VCardSubtitle: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VChip: passThrough,
  VCol: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VDivider: { template: '<hr />' },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VExpansionPanel: passThrough,
  VExpansionPanelText: passThrough,
  VExpansionPanelTitle: passThrough,
  VExpansionPanels: passThrough,
  VIcon: { template: '<i aria-hidden="true" />' },
  VNavigationDrawer: {
    props: ['modelValue'],
    template: '<aside v-if="modelValue" data-testid="cvat-import-facts-drawer"><slot /></aside>',
  },
  VProgressLinear: passThrough,
  VRow: passThrough,
  VSheet: passThrough,
  VSkeletonLoader: { template: '<div aria-label="加载中" />' },
  VSpacer: { template: '<span />' },
}

function mountDetail(
  run: Record<string, unknown> | null,
  permissions = [
    'plugin.training-cvat.import.read',
    'plugin.training-cvat.import.write',
    'plugin.training-cvat.import.cancel',
  ],
  postFailure = false,
) {
  return mount(CvatImportDetail, {
    props: {
      projectId: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb',
      importRunId: '94802e79-a693-4351-9603-b4a8975eaca1',
    },
    global: {
      provide: {
        httpClient: {
          get: vi.fn(async () => run && { project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', ...run }),
          post: vi.fn(async () => {
            if (postFailure) throw new Error('request failed')
            return run
          }),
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

beforeEach(() => {
  routerMocks.query = {}
  routerMocks.replace.mockReset()
})

describe('CvatImportDetail', () => {
  it('explains a failed import and gives a concrete recovery action', async () => {
    const wrapper = mountDetail({
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      dataset_name: '道路缺陷',
      source_kind: 'task',
      source_id: 19,
      source_name_snapshot: '路面裂缝标注',
      template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1',
      status: 'failed',
      progress: 64,
      content_hash: '',
      dataset_version_id: null,
      consumption_profile_id: null,
      error_code: 'export_url_expired',
      error_summary: 'CVAT 导出链接已过期',
    })

    await flushPromises()

    expect(wrapper.text()).toContain('导入失败')
    expect(wrapper.text()).toContain('发生了什么')
    expect(wrapper.text()).toContain('CVAT 导出链接已过期')
    expect(wrapper.text()).toContain('下一步怎么做')
    expect(wrapper.text()).toContain('重试导入')
  })

  it('turns a completed import into a clear next-step page', async () => {
    const wrapper = mountDetail({
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      dataset_name: '道路缺陷',
      source_kind: 'project',
      source_id: 12,
      source_name_snapshot: '道路缺陷标注',
      template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1',
      status: 'completed',
      progress: 100,
      content_hash: 'a'.repeat(64),
      dataset_version_id: 'dataset-version-1',
      consumption_profile_id: 'profile-1',
      error_code: '',
      error_summary: '',
    })

    await flushPromises()

    expect(wrapper.text()).toContain('数据集已准备好')
    expect(wrapper.text()).toContain('可在训练任务提交页选择此数据集版本，或复制版本 ID 使用。')
    expect(wrapper.text()).not.toContain('当前提交页不会通过深链预选版本')
    expect(wrapper.text()).toContain('复制数据集版本 ID')
    expect(wrapper.html()).not.toContain('datasetVersionId')
    expect(wrapper.html()).not.toContain('/jobs/new')
  })

  it('shows a load error instead of leaving a missing response in a skeleton state', async () => {
    const wrapper = mountDetail(null)

    await flushPromises()

    expect(wrapper.text()).toContain('无法读取导入任务')
    expect(wrapper.text()).toContain('重新读取')
  })

  it('shows a load error for a malformed detail response', async () => {
    const wrapper = mountDetail({ id: '94802e79-a693-4351-9603-b4a8975eaca1' })

    await flushPromises()

    expect(wrapper.text()).toContain('无法读取导入任务')
    expect(wrapper.text()).toContain('重新读取')
  })

  it('keeps a failed retry actionable when the backend request fails', async () => {
    const wrapper = mountDetail({
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      dataset_name: '道路缺陷',
      source_kind: 'task',
      source_id: 19,
      source_name_snapshot: '路面裂缝标注',
      template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1',
      status: 'failed',
      progress: 64,
    }, [
      'plugin.training-cvat.import.read',
      'plugin.training-cvat.import.write',
    ], true)

    await flushPromises()
    const retryButton = wrapper.findAll('button').find(button => button.text().includes('重试导入'))
    expect(retryButton).toBeDefined()
    await retryButton?.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('操作没有完成')
    expect(wrapper.text()).toContain('再次尝试重试')
  })

  it('hides cancel and retry actions when the viewer lacks write permissions', async () => {
    const wrapper = mountDetail({
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      dataset_name: '道路缺陷',
      source_kind: 'task',
      source_id: 19,
      source_name_snapshot: '路面裂缝标注',
      template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1',
      status: 'failed',
      progress: 64,
      content_hash: '',
      dataset_version_id: null,
      consumption_profile_id: null,
      error_code: 'export_url_expired',
      error_summary: 'CVAT 导出链接已过期',
    }, ['plugin.training-cvat.import.read'])

    await flushPromises()

    expect(wrapper.text()).not.toContain('取消导入')
    expect(wrapper.text()).not.toContain('重试导入')
  })

  it('opens import facts in a temporary desktop drawer instead of pinning a side column', async () => {
    const wrapper = mountDetail({
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      dataset_name: '道路缺陷',
      source_kind: 'task',
      source_id: 19,
      source_name_snapshot: '路面裂缝标注',
      template_id: 'ultralytics-yolo-detect',
      requested_version: 'v1',
      status: 'failed',
      progress: 64,
    })

    await flushPromises()
    const openButton = wrapper.findAll('button').find(button => button.text().includes('查看导入内容'))
    expect(openButton).toBeDefined()
    expect(wrapper.find('[data-testid="cvat-import-facts-drawer"]').exists()).toBe(false)
    await openButton?.trigger('click')
    expect(wrapper.find('[data-testid="cvat-import-facts-drawer"]').exists()).toBe(true)
  })
})
