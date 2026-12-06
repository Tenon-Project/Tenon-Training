import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useEnvPresetCatalog } from '../../frontend/composables/useEnvPresetCatalog.ts'

const projectA = 'dde1cda7-428b-42fc-94c3-e3d3c2e3b5e9'
const projectB = '66c00f28-53c0-4988-80e7-5b362f73feb7'
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function collection(project: string, name = 'Environment') { return { list: [{ id: project, project_id: project, name, archived: false }], maxPage: 1, currentPage: 1, project_name: name } }
function harness(get: ReturnType<typeof vi.fn>) {
  const projectId = ref(projectA)
  const selectedId = ref('')
  const detailOpen = ref(false)
  let catalog!: ReturnType<typeof useEnvPresetCatalog>
  const wrapper = mount(defineComponent({ setup() {
    catalog = useEnvPresetCatalog({ projectId, selectedId, detailOpen, page: ref(1), pageSize: 20, search: ref(''), framework: ref(''), status: ref('all') })
    return () => h('div')
  } }), { global: { provide: { httpClient: { get } } } })
  return { wrapper, catalog, projectId, selectedId, detailOpen }
}
describe('环境目录读取作用域', () => {
  it('项目名补读失败不清空成功目录', async () => {
    const value = { ...collection(projectA), project_name: undefined }
    const ctx = harness(vi.fn().mockResolvedValueOnce(value).mockRejectedValueOnce(new Error('Metadata unavailable')))
    await ctx.catalog.load()
    expect(ctx.catalog.presets.value).toHaveLength(1)
    expect(ctx.catalog.projectName.value).toBe('')
    expect(ctx.catalog.loadError.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each(['success', 'failure'])('切项目允许新读取，旧%s不得覆盖新数据或错误', async outcome => {
    const old = deferred<ReturnType<typeof collection>>()
    const get = vi.fn().mockReturnValueOnce(old.promise).mockResolvedValueOnce(collection(projectB, 'Current'))
    const ctx = harness(get)
    const pending = ctx.catalog.load()
    const signal = get.mock.calls[0][1].signal as AbortSignal
    ctx.projectId.value = projectB
    expect(signal.aborted).toBe(true)
    expect(ctx.catalog.presets.value).toEqual([])
    await ctx.catalog.load()
    if (outcome === 'success') old.resolve(collection(projectA, 'Old'))
    else old.reject(new Error('Old service failure'))
    await pending
    expect(ctx.catalog.presets.value[0].name).toBe('Current')
    expect(ctx.catalog.projectName.value).toBe('Current')
    expect(ctx.catalog.loadError.value).toBe('')
    expect(ctx.selectedId.value).toBe(projectB)
    ctx.wrapper.unmount()
  })
  it('A到B再到A使旧结果失效', async () => {
    const old = deferred<ReturnType<typeof collection>>()
    const ctx = harness(vi.fn().mockReturnValueOnce(old.promise).mockResolvedValueOnce(collection(projectA, 'New')))
    const pending = ctx.catalog.load()
    ctx.projectId.value = projectB
    ctx.projectId.value = projectA
    await ctx.catalog.load()
    old.resolve(collection(projectA, 'Old'))
    await pending
    expect(ctx.catalog.presets.value[0].name).toBe('New')
    ctx.wrapper.unmount()
  })
  it('拒绝上游返回跨项目资源并展示真实错误', async () => {
    const ctx = harness(vi.fn().mockResolvedValue(collection(projectB)))
    await ctx.catalog.load()
    expect(ctx.catalog.presets.value).toEqual([])
    expect(ctx.detailOpen.value).toBe(false)
    expect(ctx.catalog.loadError.value).toBe('环境预设加载失败，请稍后重试。')
    expect(ctx.catalog.readFailed.value).toBe(true)
    ctx.catalog.loadError.value = ''
    expect(ctx.catalog.readFailed.value).toBe(true)
    ctx.wrapper.unmount()
  })
  it('卸载取消读取，迟到内容不能写回', async () => {
    const old = deferred<ReturnType<typeof collection>>()
    const get = vi.fn().mockReturnValue(old.promise)
    const ctx = harness(get)
    const pending = ctx.catalog.load()
    ctx.wrapper.unmount()
    expect((get.mock.calls[0][1].signal as AbortSignal).aborted).toBe(true)
    old.resolve(collection(projectA))
    await pending
    await flushPromises()
    expect(ctx.catalog.presets.value).toEqual([])
  })
})
