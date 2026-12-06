import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useCvatImportDetail } from '../../../frontend/composables/useCvatImportDetail.ts'

const navigation = vi.hoisted(() => ({ replace: vi.fn() }))
vi.mock('vue-router', () => ({ useRouter: () => navigation }))
const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const first = '94802e79-a693-4351-9603-b4a8975eaca1'
const second = 'c0d1e2f3-a4b5-4678-9012-abcdef123414'
function record(id = first, status = 'failed', projectId = project) {
  return { id, project_id: projectId, dataset_name: `数据集-${id}`, source_kind: 'task', source_id: 19,
    source_name_snapshot: '道路标注', template_id: 'ultralytics-yolo-detect', requested_version: 'v1', status, progress: 64 }
}
function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(get = vi.fn().mockResolvedValue(record()), post = vi.fn(), writable = true) {
  const projectId = ref(project)
  const importRunId = ref(first)
  const permission = ref(writable)
  const notify = vi.fn()
  let detail!: ReturnType<typeof useCvatImportDetail>
  const wrapper = mount(defineComponent({ setup() {
    detail = useCvatImportDetail(projectId, importRunId)
    return () => h('div')
  } }), { global: { provide: { httpClient: { get, post }, pluginFrontendHost: {
    hasPermission: () => permission.value, notify,
  } } } })
  return { wrapper, detail, projectId, importRunId, permission, notify, get, post }
}
beforeEach(() => navigation.replace.mockReset())

describe('CVAT详情资源与动作生命周期', () => {
  it('切换资源中止旧读取且乱序响应不能覆盖新详情或loading', async () => {
    const a = deferred()
    const b = deferred()
    const get = vi.fn().mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const ctx = harness(get)
    ctx.importRunId.value = second
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    a.resolve(record())
    await flushPromises()
    expect(ctx.detail.run.value).toBeNull()
    expect(ctx.detail.loadingNow.value).toBe(true)
    b.resolve(record(second))
    await flushPromises()
    expect(ctx.detail.run.value?.id).toBe(second)
    expect(ctx.detail.loadingNow.value).toBe(false)
    ctx.wrapper.unmount()
  })

  it.each([
    record(second), record(first, 'failed', second), { ...record(), status: 'unknown' }, { ...record(), source_id: -1 },
  ])('拒绝错资源、错项目或无效状态/来源的详情', async value => {
    const ctx = harness(vi.fn().mockResolvedValue(value))
    await flushPromises()
    expect(ctx.detail.loadError.value).toBe(true)
    expect(ctx.detail.run.value).toBeNull()
    ctx.wrapper.unmount()
  })

  it('刷新读取去重，失败和重试不通知内部错误', async () => {
    const request = deferred()
    const get = vi.fn().mockResolvedValueOnce(record()).mockReturnValueOnce(request.promise).mockResolvedValueOnce(record())
    const ctx = harness(get)
    await flushPromises()
    ctx.detail.refreshNow()
    ctx.detail.refreshNow()
    expect(get).toHaveBeenCalledTimes(2)
    request.reject(new Error('token=private'))
    await flushPromises()
    expect(ctx.detail.loadError.value).toBe(true)
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.detail.refreshNow()
    await flushPromises()
    expect(ctx.detail.loadError.value).toBe(false)
    expect(ctx.detail.run.value?.id).toBe(first)
    ctx.wrapper.unmount()
  })

  it('只读方法调用和失效确认不能发起写请求', async () => {
    const ctx = harness(vi.fn().mockResolvedValue(record(first, 'queued')), vi.fn(), false)
    await flushPromises()
    ctx.detail.requestCancel()
    ctx.detail.cancelConfirmDialog.value = true
    await ctx.detail.cancel()
    await ctx.detail.retry()
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.permission.value = true
    ctx.detail.requestCancel()
    ctx.importRunId.value = second
    await ctx.detail.cancel()
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('重试双击只发送一次，新任务切换后重新加载其详情', async () => {
    const request = deferred()
    const ctx = harness(vi.fn().mockImplementation(async (url: string) => record(url.includes(second) ? second : first)), vi.fn(() => request.promise))
    navigation.replace.mockImplementation(async () => { ctx.importRunId.value = second })
    await flushPromises()
    const action = ctx.detail.retry()
    await ctx.detail.retry()
    expect(ctx.post).toHaveBeenCalledTimes(1)
    request.resolve(record(second, 'queued'))
    await action
    await flushPromises()
    expect(navigation.replace).toHaveBeenCalledWith(`/plugins/training-cvat/projects/${project}/imports/${second}`)
    expect(ctx.detail.run.value?.id).toBe(second)
    expect(ctx.get).toHaveBeenCalledTimes(2)
    ctx.wrapper.unmount()
  })

  it('切项目后旧写响应不导航、不通知、不覆盖当前详情', async () => {
    const request = deferred()
    const ctx = harness(vi.fn().mockResolvedValueOnce(record()).mockImplementation(async () => record(second, 'failed', second)), vi.fn(() => request.promise))
    await flushPromises()
    const action = ctx.detail.retry()
    ctx.projectId.value = second
    ctx.importRunId.value = second
    request.resolve(record(second, 'queued'))
    await action
    await flushPromises()
    expect(navigation.replace).not.toHaveBeenCalled()
    expect(ctx.notify).not.toHaveBeenCalled()
    expect(ctx.detail.run.value?.project_id).toBe(second)
    ctx.wrapper.unmount()
  })

  it('卸载中止读取且迟到异常不产生通知', async () => {
    const request = deferred()
    const ctx = harness(vi.fn(() => request.promise))
    ctx.wrapper.unmount()
    expect(ctx.get.mock.calls[0][1].signal.aborted).toBe(true)
    request.reject(new Error('late private error'))
    await flushPromises()
    expect(ctx.notify).not.toHaveBeenCalled()
    expect(ctx.detail.run.value).toBeNull()
  })

  it('取消需要确认且重复点击去重，已完成响应不谎报取消成功', async () => {
    const request = deferred()
    const ctx = harness(vi.fn().mockResolvedValue(record(first, 'queued')), vi.fn(() => request.promise))
    await flushPromises()
    await ctx.detail.cancel()
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.detail.requestCancel()
    const action = ctx.detail.cancel()
    await ctx.detail.cancel()
    expect(ctx.post).toHaveBeenCalledTimes(1)
    request.resolve(record(first, 'completed'))
    await action
    expect(ctx.detail.run.value?.status).toBe('completed')
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('重试返回其他项目不能导航或通知成功', async () => {
    const ctx = harness(vi.fn().mockResolvedValue(record()), vi.fn().mockResolvedValue(record(second, 'queued', second)))
    await flushPromises()
    await ctx.detail.retry()
    expect(ctx.detail.actionError.value).toBe('retry')
    expect(navigation.replace).not.toHaveBeenCalled()
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
})
