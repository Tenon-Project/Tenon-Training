import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useEnvPresetDelete } from '../../frontend/composables/useEnvPresetDelete.ts'
interface PresetResource { id: string; project_id: string; name: string }

const item: PresetResource = { id: '8cd1bcc0-575f-4a57-8ce2-31058727f0fa', project_id: '66c00f28-53c0-4988-80e7-5b362f73feb7', name: 'PyTorch 环境' }
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(confirm: ReturnType<typeof vi.fn>, post = vi.fn().mockResolvedValue({ deleted: false })) {
  const projectId = ref(item.project_id)
  const presets = ref([item])
  const canDelete = ref(true)
  const loading = ref(false)
  let generation = 0
  const reload = vi.fn(async () => undefined)
  const notify = vi.fn()
  let operation!: ReturnType<typeof useEnvPresetDelete>
  const wrapper = mount(defineComponent({ setup() {
    operation = useEnvPresetDelete({ projectId, presets, canDelete, loading, readGeneration: () => generation, reload })
    return () => h('div')
  } }), { global: { provide: { httpClient: { post }, pluginFrontendHost: { confirm, notify } } } })
  return { wrapper, operation, projectId, presets, canDelete, post, notify, confirm, reload, invalidate: () => { loading.value = true }, resetScope: () => generation++ }
}
describe('环境预设删除确认与作用域边界', () => {
  it('确认前即去重，重复事件仅一次确认与原空payload请求', async () => {
    const decision = deferred<boolean>()
    const ctx = harness(vi.fn().mockReturnValue(decision.promise))
    const first = ctx.operation.onDeletePreset(item)
    await ctx.operation.onDeletePreset(item)
    expect(ctx.confirm).toHaveBeenCalledTimes(1)
    expect(ctx.post).not.toHaveBeenCalled()
    decision.resolve(true)
    await first
    expect(ctx.post).toHaveBeenCalledTimes(1)
    expect(ctx.post.mock.calls[0][1]).toEqual({})
    expect(ctx.reload).toHaveBeenCalledTimes(1)
    expect(ctx.operation.deletingPresetId.value).toBe('')
    ctx.wrapper.unmount()
  })
  it('取消后释放锁，允许重新确认且不发POST', async () => {
    const ctx = harness(vi.fn().mockResolvedValue(false))
    await ctx.operation.onDeletePreset(item)
    await ctx.operation.onDeletePreset(item)
    expect(ctx.confirm).toHaveBeenCalledTimes(2)
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.operation.deletingPresetId.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each(['project', 'removed', 'permission', 'loading', 'aba', 'unmount'])('确认期间%s变化后拒绝POST', async kind => {
    const decision = deferred<boolean>()
    const ctx = harness(vi.fn().mockReturnValue(decision.promise))
    const operation = ctx.operation.onDeletePreset(item)
    if (kind === 'project') ctx.projectId.value = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    if (kind === 'removed') ctx.presets.value = []
    if (kind === 'permission') ctx.canDelete.value = false
    if (kind === 'loading') ctx.invalidate()
    if (kind === 'aba') { ctx.projectId.value = 'other'; ctx.resetScope(); ctx.projectId.value = item.project_id; ctx.resetScope() }
    if (kind === 'unmount') ctx.wrapper.unmount()
    decision.resolve(true)
    await operation
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('拒绝无权限与不在当前授权列表的伪造资源', async () => {
    const ctx = harness(vi.fn())
    await ctx.operation.onDeletePreset({ ...item, id: 'foreign' })
    ctx.canDelete.value = false
    await ctx.operation.onDeletePreset(item)
    expect(ctx.confirm).not.toHaveBeenCalled()
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('旧项目POST失败不向新页面通知或重载', async () => {
    const request = deferred<unknown>()
    const ctx = harness(vi.fn().mockResolvedValue(true), vi.fn().mockReturnValue(request.promise))
    const operation = ctx.operation.onDeletePreset(item)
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
    await ctx.operation.onDeletePreset(item)
    expect(ctx.notify).toHaveBeenCalledWith('提交删除请求失败，请重试', 'error')
    expect(ctx.reload).not.toHaveBeenCalled()
    expect(ctx.operation.deletingPresetId.value).toBe('')
    ctx.wrapper.unmount()
  })
})
