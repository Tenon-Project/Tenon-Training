import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useDatasetDelete } from '../../../frontend/composables/useDatasetDelete.ts'
import type { DatasetListItem } from '../../../frontend/utils/datasetList.ts'

const item: DatasetListItem = {
  id: 'd0800000-0000-0000-0000-000000000001', project_id: '66c00f28-53c0-4988-80e7-5b362f73feb7',
  name: '训练集', archived: false, default_branch_name: 'main', latest_version_id: '', latest_version: '',
  version_count: 0, latest_file_count: 0, latest_size_bytes: 0, referenced_job_count: 0,
  governance: { schema: '', profile: '', quality: '' },
}
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(confirm: ReturnType<typeof vi.fn>, post = vi.fn().mockResolvedValue({ deleted: true })) {
  const projectId = ref(item.project_id)
  const datasets = ref([item])
  const canWrite = ref(true)
  let generation = 0
  const reload = vi.fn(async () => undefined)
  const notify = vi.fn()
  let operation!: ReturnType<typeof useDatasetDelete>
  const wrapper = mount(defineComponent({ setup() {
    operation = useDatasetDelete({ projectId, datasets, canWrite, readGeneration: () => generation, reload })
    return () => h('div')
  } }), { global: { provide: { httpClient: { post }, pluginFrontendHost: { confirm, notify } } } })
  return { wrapper, operation, projectId, datasets, canWrite, post, notify, confirm, reload, invalidate: () => generation++ }
}
describe('数据集删除确认与作用域边界', () => {
  it('确认前即去重，重复事件仅一次确认与原空payload请求', async () => {
    const decision = deferred<boolean>()
    const ctx = harness(vi.fn().mockReturnValue(decision.promise))
    const first = ctx.operation.onDelete(item)
    await ctx.operation.onDelete(item)
    expect(ctx.confirm).toHaveBeenCalledTimes(1)
    expect(ctx.post).not.toHaveBeenCalled()
    decision.resolve(true)
    await first
    expect(ctx.post).toHaveBeenCalledTimes(1)
    expect(ctx.post.mock.calls[0][1]).toEqual({})
    expect(ctx.reload).toHaveBeenCalledTimes(1)
    expect(ctx.operation.deletingDatasetId.value).toBe('')
    ctx.wrapper.unmount()
  })
  it('确认过期后再次确认才重提，服务不可用时不刷新', async () => {
    const post = vi.fn().mockResolvedValueOnce({ deleted: false, state: 'expired', approval_id: 'old' })
      .mockResolvedValueOnce({ deleted: false, state: 'pending_approval_unavailable' })
    const ctx = harness(vi.fn().mockResolvedValue(true), post)
    await ctx.operation.onDelete(item)
    expect(post).toHaveBeenCalledTimes(1)
    await ctx.operation.onDelete(item)
    expect(post.mock.calls[1][1]).toEqual({ approval_token: 'retry-delete:old' })
    expect(ctx.notify).toHaveBeenLastCalledWith('审批暂不可用', 'warning')
    expect(ctx.reload).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('取消后释放锁，允许重新确认且不发POST', async () => {
    const ctx = harness(vi.fn().mockResolvedValue(false))
    await ctx.operation.onDelete(item)
    await ctx.operation.onDelete(item)
    expect(ctx.confirm).toHaveBeenCalledTimes(2)
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.operation.deletingDatasetId.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each(['project', 'removed', 'permission', 'generation', 'unmount'])('确认期间%s变化后拒绝POST', async kind => {
    const decision = deferred<boolean>()
    const ctx = harness(vi.fn().mockReturnValue(decision.promise))
    const operation = ctx.operation.onDelete(item)
    if (kind === 'project') ctx.projectId.value = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    if (kind === 'removed') ctx.datasets.value = []
    if (kind === 'permission') ctx.canWrite.value = false
    if (kind === 'generation') ctx.invalidate()
    if (kind === 'unmount') ctx.wrapper.unmount()
    decision.resolve(true)
    await operation
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('拒绝无权限与不在当前授权列表的伪造资源', async () => {
    const ctx = harness(vi.fn())
    await ctx.operation.onDelete({ ...item, id: 'foreign' })
    ctx.canWrite.value = false
    await ctx.operation.onDelete(item)
    expect(ctx.confirm).not.toHaveBeenCalled()
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('旧项目POST失败不向新页面通知或重载', async () => {
    const request = deferred<unknown>()
    const ctx = harness(vi.fn().mockResolvedValue(true), vi.fn().mockReturnValue(request.promise))
    const operation = ctx.operation.onDelete(item)
    await flushPromises()
    ctx.projectId.value = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    request.reject(new Error('private error'))
    await operation
    expect(ctx.notify).not.toHaveBeenCalled()
    expect(ctx.reload).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('当前失败使用本地化通知，释放锁供重试', async () => {
    const ctx = harness(vi.fn().mockResolvedValue(true), vi.fn().mockRejectedValue(new Error('private error')))
    await ctx.operation.onDelete(item)
    expect(ctx.notify).toHaveBeenCalledWith('提交删除请求失败，请重试', 'error')
    expect(ctx.reload).not.toHaveBeenCalled()
    expect(ctx.operation.deletingDatasetId.value).toBe('')
    ctx.wrapper.unmount()
  })
})
