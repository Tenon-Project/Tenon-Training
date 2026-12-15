import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import DatasetDetail from '../../../frontend/DatasetDetail.vue'

/**
 * 分支列表随详情加载与 @changed 刷新（回归：load() 曾把 branches 重置为 []
 * 且从不重拉，导致面板内建/锁/删分支后 tags Tab 分支区永远停留在旧状态）。
 */
describe('Dataset detail branches loading', () => {
  async function makeHarness(initialBranches: Array<Record<string, unknown>>) {
    let branchesCalls = 0
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/datasets/d/branches')) {
        branchesCalls += 1
        // 真实契约为分页信封 {list, total, page, page_size}（H.paginated_response）
        return { list: branchesCalls === 1 ? [] : initialBranches, total: 0, page: 1, page_size: 200, max_page: 1 }
      }
      if (url.endsWith('/datasets/d')) {
        return { id: 'd', project_id: 'p', name: 'Images', archived: false, default_branch: { id: 'b1', name: 'main' }, tags: [] }
      }
      if (url.endsWith('/projects/p')) return { name: 'P' }
      return { list: [], maxPage: 0, currentPage: 1 }
    })
    const refsPanel = {
      props: ['branches', 'tags', 'versions', 'canWrite', 'canAdmin'],
      emits: ['changed', 'select-branch', 'browse-version', 'merge'],
      template: '<div role="refs-panel"><span data-test="refs-branch-count">{{ branches.length }}</span><button data-test="refs-changed" @click="$emit(\'changed\')">changed</button></div>',
    }
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/datasets/:datasetId', component: DatasetDetail },
        { path: '/plugins/training-core/projects', component: { template: '<div />' } },
      ],
    })
    await router.push('/datasets/d?projectId=p&tab=tags')
    const wrapper = mount(DatasetDetail, {
      global: {
        plugins: [router],
        provide: { httpClient: { get }, pluginFrontendHost: { hasPermission: () => true } },
        stubs: {
          VContainer: { template: '<main><slot /></main>' },
          VBtn: { template: '<button><slot /></button>' },
          VCard: { template: '<section><slot /></section>' },
          VIcon: true,
          VSpacer: true,
          VAlert: true,
          VProgressCircular: true,
          VSkeletonLoader: true,
          VAvatar: { template: '<div><slot /></div>' },
          VTooltip: { template: '<div class="v-tooltip-stub"><slot name="activator" :props="{}" /><slot /></div>' },
          VTabs: { template: '<nav><slot /></nav>' },
          VTab: { template: '<span><slot /></span>' },
          VMenu: true,
          VList: true,
          VListItem: true,
          VWindow: { template: '<div><slot /></div>' },
          VWindowItem: { template: '<div><slot /></div>' },
          VRow: { template: '<div><slot /></div>' },
          VCol: { template: '<div><slot /></div>' },
          VSelect: true,
          DatasetBranchSelector: true,
          DatasetVersionHistory: true,
          DatasetVersions: true,
          DatasetTagManager: true,
          DatasetMergeDialog: true,
          DatasetBranchesAndTagsPanel: refsPanel,
          DatasetUploadDialog: { props: ['modelValue'], emits: ['committed'], template: '<div v-if="modelValue" role="dialog"><button @click="$emit(\'committed\', {id: \'version\'})">Commit version</button></div>' },
        },
      },
    })
    return { wrapper, get, branchesCalls: () => branchesCalls }
  }

  it('fetches the branch list on initial detail load', async () => {
    const { wrapper, get, branchesCalls } = await makeHarness([
      { id: 'b1', name: 'main', head_version_id: 'v1' },
      { id: 'b2', name: 'exp-a26', head_version_id: 'v1' },
    ])
    await flushPromises()
    // 首次加载即拉取分支列表（修复前 load() 只重置为 []，分支区恒为空）
    expect(branchesCalls()).toBe(1)
    expect(get.mock.calls.some(([url]) => String(url).endsWith('/datasets/d/branches'))).toBe(true)
    wrapper.unmount()
  })

  it('refreshes the branch list when the refs panel emits changed (create/lock/delete)', async () => {
    const { wrapper, branchesCalls } = await makeHarness([
      { id: 'b1', name: 'main', head_version_id: 'v1' },
      { id: 'b2', name: 'exp-a26', head_version_id: 'v1' },
    ])
    await flushPromises()
    expect(wrapper.get('[data-test="refs-branch-count"]').text()).toBe('0')
    // 面板内成功建分支后 emit('changed')：父组件 load() 必须重新拉取分支列表，
    // 面板 props 随之从 0 变为 2（修复前列表永远停留在空态）。
    await wrapper.get('[data-test="refs-changed"]').trigger('click')
    await flushPromises()
    expect(branchesCalls()).toBe(2)
    expect(wrapper.get('[data-test="refs-branch-count"]').text()).toBe('2')
    wrapper.unmount()
  })
})
