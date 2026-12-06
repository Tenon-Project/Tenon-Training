import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useCvatImportRuns } from '../../../frontend/composables/useCvatImportRuns.ts'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const first = '94802e79-a693-4351-9603-b4a8975eaca1'
const second = 'c0d1e2f3-a4b5-4678-9012-abcdef123414'
function record(id = first, projectId = project) {
  return { id, project_id: projectId, dataset_name: '道路数据集', source_kind: 'task', source_id: 19,
    source_name_snapshot: '标注任务', template_id: 'ultralytics-yolo-detect', requested_version: 'v1', status: 'failed', progress: 64 }
}
function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(get: ReturnType<typeof vi.fn>) {
  const projectId = ref(project)
  const notify = vi.fn()
  let list!: ReturnType<typeof useCvatImportRuns>
  const wrapper = mount(defineComponent({ setup() {
    list = useCvatImportRuns(projectId)
    return () => h('div')
  } }), { global: { provide: { httpClient: { get }, pluginFrontendHost: { notify } } } })
  return { wrapper, list, projectId, notify }
}

describe('CVAT记录列表请求边界', () => {
  it('项目切换中止旧请求，不接受其迟到列表或结束新loading', async () => {
    const a = deferred()
    const b = deferred()
    const get = vi.fn().mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const ctx = harness(get)
    ctx.projectId.value = second
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    a.resolve({ items: [record()] })
    await flushPromises()
    expect(ctx.list.runs.value).toEqual([])
    expect(ctx.list.busy.value).toBe(true)
    b.resolve({ items: [record(second, second)] })
    await flushPromises()
    expect(ctx.list.runs.value[0].project_id).toBe(second)
    ctx.wrapper.unmount()
  })

  it('重复刷新去重，失败保留同项目最后有效列表及详情', async () => {
    const request = deferred()
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] }).mockReturnValueOnce(request.promise)
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openRun(ctx.list.runs.value[0])
    const refresh = ctx.list.load()
    await ctx.list.load()
    expect(get).toHaveBeenCalledTimes(2)
    request.reject(new Error('secret=private'))
    await refresh
    expect(ctx.list.loadError.value).toBe(true)
    expect(ctx.list.runs.value).toHaveLength(1)
    expect(ctx.list.selectedRun.value?.id).toBe(first)
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it.each([
    { items: [record(first, second)] },
    { items: [record(), record()] },
    { items: [record(), record(first.replaceAll('-', ''))] },
    { items: 'invalid' },
    { items: [{ ...record(), format_name_snapshot: { name: 'invalid' } }] },
    { items: [{ ...record(), include_images: 'false' }] },
    { items: [{ ...record(), progress: 1.5 }] },
  ])('错项目/重复资源/畸形列表不能成为成功空态', async value => {
    const ctx = harness(vi.fn().mockResolvedValue(value))
    await flushPromises()
    expect(ctx.list.loaded.value).toBe(true)
    expect(ctx.list.loadError.value).toBe(true)
    expect(ctx.list.runs.value).toEqual([])
    ctx.wrapper.unmount()
  })

  it('失败重试恢复真正空列表，不保持错误状态', async () => {
    const ctx = harness(vi.fn().mockRejectedValueOnce(new Error('service failure')).mockResolvedValueOnce({ items: [] }))
    await flushPromises()
    expect(ctx.list.loadError.value).toBe(true)
    await ctx.list.load()
    expect(ctx.list.loadError.value).toBe(false)
    expect(ctx.list.runs.value).toEqual([])
    ctx.wrapper.unmount()
  })

  it('刷新更新当前详情，记录消失后关闭；伪造资源事件不能打开', async () => {
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] })
      .mockResolvedValueOnce({ items: [{ ...record(), progress: 80 }] }).mockResolvedValueOnce({ items: [] })
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openRun(record(second))
    expect(ctx.list.detailOpen.value).toBe(false)
    ctx.list.openRun(ctx.list.runs.value[0])
    await ctx.list.load()
    expect(ctx.list.selectedRun.value?.progress).toBe(80)
    await ctx.list.load()
    expect(ctx.list.detailOpen.value).toBe(false)
    expect(ctx.list.selectedRun.value).toBeNull()
    ctx.wrapper.unmount()
  })

  it('项目切换清除旧详情，卸载中止读取且不通知', async () => {
    const request = deferred()
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] }).mockReturnValueOnce(request.promise)
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openRun(ctx.list.runs.value[0])
    ctx.projectId.value = second
    expect(ctx.list.detailOpen.value).toBe(false)
    expect(ctx.list.selectedRun.value).toBeNull()
    ctx.wrapper.unmount()
    expect(get.mock.calls[1][1].signal.aborted).toBe(true)
    request.reject(new Error('late private failure'))
    await flushPromises()
    expect(ctx.notify).not.toHaveBeenCalled()
    expect(ctx.list.loadError.value).toBe(false)
  })
})
