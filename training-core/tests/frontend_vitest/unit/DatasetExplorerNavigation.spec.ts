import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
// 保留 vuetify 其余导出：插件 UI 会间接引入宿主代码编辑器，
// 它需要 useTheme / createVuetify 等真实导出才能被导入。
vi.mock('vuetify', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vuetify')>()),
  useDisplay: () => ({ width: ref(1400) }),
}))
import DatasetResourceExplorer from '../../../frontend/DatasetResourceExplorer.vue'

describe('Dataset explorer directory navigation', () => {
  it('keeps a clicked directory in the URL and restores it on remount', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/datasets/:datasetId/resources', component: DatasetResourceExplorer }] })
    await router.push('/datasets/d/resources?projectId=p&versionId=v')
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/branches')) return { list: [] }
      if (url.split('?')[0].endsWith('/versions')) return { list: [{ id: 'v', version: 'v1' }], maxPage: 1, currentPage: 1 }
      return { id: 'd', project_id: 'p', name: 'Images' }
    })
    const files = [{ path: 'train/classes/labels.txt', type: 'file', size_bytes: 0, blob_hash: '', mime_type: 'text/plain', is_symlink: false, link_target: '' }]
    const globals = { plugins: [router], provide: { httpClient: { get } }, stubs: {
      VContainer: { template: '<main><slot /></main>' }, VCard: { template: '<section><slot /></section>' },
      VBtn: { template: '<button><slot /></button>' }, VTextField: true, VSelect: true, VIcon: true, VSpacer: true,
      VNavigationDrawer: true, VBottomSheet: true, DatasetResourcePreviewPanel: true,
      DatasetFileTree: { props: ['initialPrefix'], emits: ['files-change'], methods: { refresh: vi.fn() }, mounted() { this.$emit('files-change', files) }, template: '<div class="tree-prefix">{{ initialPrefix }}</div>' },
    } }
    const wrapper = mount(DatasetResourceExplorer, { global: globals })
    await flushPromises()
    await wrapper.find('.resource-file-table__row--item').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.path).toBe('train/')
    expect(wrapper.find('.tree-prefix').text()).toBe('train/')
    wrapper.unmount()
    const restored = mount(DatasetResourceExplorer, { global: globals })
    await flushPromises()
    expect(restored.find('.tree-prefix').text()).toBe('train/')
    expect(restored.find('.resource-file-table__row--item').text()).toContain('上级目录')
    restored.unmount()
  })
})
