import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, onMounted, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import DatasetResourceExplorer from '../../../frontend/DatasetResourceExplorer.vue'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const dataset = '94802e79-a693-4351-9603-b4a8975eaca1'
const version = 'c0d1e2f3-a4b5-4678-9012-abcdef123414'
const branch = 'b7e6a5f4-0c1d-4e2f-9a3b-5c6d7e8f9a0b'
vi.mock('vue-router', () => ({ useRoute: () => ({ params: { datasetId: dataset }, query: { projectId: project, versionId: version, branchId: branch, path: 'README.md' } }),
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }))
// 保留 vuetify 其余导出：插件 UI 会间接引入宿主代码编辑器，
// 它需要 useTheme / createVuetify 等真实导出才能被导入。
vi.mock('vuetify', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vuetify')>()),
  useDisplay: () => ({ width: ref(1440) }),
}))
const file = { path: 'README.md', type: 'file', size_bytes: 12, blob_hash: 'a'.repeat(64), mime_type: 'text/markdown', is_symlink: false, link_target: '' }
const pass = { template: '<div><slot /></div>' }
function deferred() {
  let resolve!: () => void
  let reject!: (error: unknown) => void
  const promise = new Promise<void>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
async function harness(copy: ReturnType<typeof vi.fn>) {
  const notify = vi.fn()
  const Tree = defineComponent({ name: 'DatasetFileTree', emits: ['files-change', 'select-file'], setup(_, { emit, expose }) {
    const refresh = () => emit('files-change', [file])
    expose({ refresh }); onMounted(refresh)
    return () => null
  } })
  const Preview = defineComponent({ name: 'DatasetResourcePreviewPanel', setup(_, { expose }) {
    expose({ canAccessFile: false, copyPath: copy }); return () => null
  } })
  const wrapper = mount(DatasetResourceExplorer, { global: { provide: {
    httpClient: { get: vi.fn(async (url: string) => url.endsWith('/branches') ? { list: [{ id: branch, name: 'main', head_version_id: version }] }
      : url.includes('/versions?') ? { list: [{ id: version, dataset_id: dataset, project_id: project, branch_id: branch, version: 'v1' }], maxPage: 1, currentPage: 1 }
      : { id: dataset, project_id: project, name: '道路数据', default_branch: { id: branch, name: 'main', head_version_id: version } }) },
    pluginFrontendHost: { notify },
  }, stubs: { DatasetFileTree: Tree, DatasetResourcePreviewPanel: Preview, VCard: pass, VContainer: pass, VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
    VNavigationDrawer: pass, VBottomSheet: pass, VIcon: pass, VChip: pass, VSelect: pass, VTextField: pass, VAlert: pass, VSpacer: pass } } })
  await flushPromises()
  return { wrapper, notify }
}

describe('查看器复制反馈', () => {
  it('预览不可用仍可复制已知路径，完成前不成功通知、重复点击去重', async () => {
    const pending = deferred()
    const copy = vi.fn(() => pending.promise)
    const { wrapper, notify } = await harness(copy)
    const button = wrapper.findAll('button').find(item => item.text() === '复制路径')!
    await button.trigger('click'); await button.trigger('click')
    expect(copy).toHaveBeenCalledTimes(1)
    expect(notify).not.toHaveBeenCalled()
    pending.resolve(); await flushPromises()
    expect(notify).toHaveBeenCalledWith('已复制文件路径', 'success')
    wrapper.unmount()
  })
  it('拒绝只显示本地化失败，不谎报成功或暴露异常内容', async () => {
    const { wrapper, notify } = await harness(vi.fn().mockRejectedValue(new Error('clipboard secret=private')))
    await wrapper.findAll('button').find(item => item.text() === '复制路径')!.trigger('click')
    await flushPromises()
    expect(notify).toHaveBeenCalledWith('无法复制文件路径，请重试', 'error')
    expect(notify).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
  it('卸载后迟到结果不通知', async () => {
    const pending = deferred()
    const { wrapper, notify } = await harness(vi.fn(() => pending.promise))
    await wrapper.findAll('button').find(item => item.text() === '复制路径')!.trigger('click')
    wrapper.unmount(); pending.resolve(); await flushPromises()
    expect(notify).not.toHaveBeenCalled()
  })
})
