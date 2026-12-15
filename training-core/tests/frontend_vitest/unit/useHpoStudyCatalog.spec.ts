import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useHpoStudyCatalog } from '../../../frontend/composables/useHpoStudyCatalog.ts'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const other = '94802e79-a693-4351-9603-b4a8975eaca1'
const id = 'c0d1e2f3-a4b5-4678-9012-abcdef123414'
function study(projectId = project) {
  return { id, project_id: projectId, experiment_id: other, name: '学习率优化', strategy: 'random', objective_metric: 'loss', direction: 'minimize', state: 'cancelled',
    max_trials: 1, max_concurrent_trials: 1, search_space: {}, job_template: {}, asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100 }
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
  let catalog!: ReturnType<typeof useHpoStudyCatalog>
  const wrapper = mount(defineComponent({ setup() { catalog = useHpoStudyCatalog(projectId); return () => h('div') } }), {
    global: { provide: { httpClient: { get }, pluginFrontendHost: { notify } } },
  })
  return { wrapper, catalog, projectId, notify }
}
describe('HPO目录读取生命周期', () => {
  it('同项目在途读取去重', async () => {
    const request = deferred()
    const get = vi.fn(() => request.promise)
    const ctx = harness(get)
    const first = ctx.catalog.load()
    const second = ctx.catalog.load()
    expect(first).toBe(second)
    expect(get).toHaveBeenCalledTimes(1)
    request.resolve([study()]); await first
    expect(ctx.catalog.items.value).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('切项目取消旧读取且迟到回复不能覆盖新目录或loading', async () => {
    const a = deferred(); const b = deferred()
    const get = vi.fn().mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const ctx = harness(get)
    const first = ctx.catalog.load()
    ctx.projectId.value = other
    const second = ctx.catalog.load()
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    a.resolve([study()]); await first
    expect(ctx.catalog.loading.value).toBe(true)
    expect(ctx.catalog.items.value).toEqual([])
    b.resolve([study(other)]); await second
    expect(ctx.catalog.items.value[0].project_id).toBe(other)
    ctx.wrapper.unmount()
  })
  it.each([
    [study(other)], [study(), { ...study(), id: id.replaceAll('-', '') }], [{ ...study(), state: 'unknown' }],
    [{ ...study(), strategy: 'eval' }], [{ ...study(), direction: 'invalid' }],
  ])('拒绝错项目、重复资源或未知状态/策略/方向', async value => {
    const ctx = harness(vi.fn().mockResolvedValue(value))
    expect(await ctx.catalog.load()).toBe(false)
    expect(ctx.catalog.items.value).toEqual([])
    expect(ctx.catalog.error.value).toBeTruthy()
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('接受 budget_exhausted 新终态行（E140）', async () => {
    const ctx = harness(vi.fn().mockResolvedValue([{ ...study(), state: 'budget_exhausted' }]))
    expect(await ctx.catalog.load()).toBe(true)
    expect(ctx.catalog.items.value[0].state).toBe('budget_exhausted')
    ctx.wrapper.unmount()
  })
  it('读取失败清除可操作上下文，重试恢复，不回显内部错误', async () => {
    const ctx = harness(vi.fn().mockResolvedValueOnce([study()]).mockRejectedValueOnce(new Error('secret=private')).mockResolvedValueOnce([study()]))
    await ctx.catalog.load(); await ctx.catalog.load()
    expect(ctx.catalog.items.value).toEqual([])
    expect(ctx.catalog.error.value).not.toContain('private')
    expect(await ctx.catalog.load()).toBe(true)
    expect(ctx.catalog.error.value).toBe('')
    ctx.wrapper.unmount()
  })
  it('写后强制刷新使旧GET失效', async () => {
    const request = deferred()
    const get = vi.fn().mockReturnValueOnce(request.promise).mockResolvedValueOnce([study()])
    const ctx = harness(get)
    const old = ctx.catalog.load()
    await ctx.catalog.load(true)
    request.resolve([{ ...study(), state: 'draft' }]); await old
    expect(ctx.catalog.items.value[0].state).toBe('cancelled')
    ctx.wrapper.unmount()
  })
  it('卸载中止请求且迟到异常不修改或通知', async () => {
    const request = deferred()
    const get = vi.fn(() => request.promise)
    const ctx = harness(get)
    const loading = ctx.catalog.load()
    ctx.wrapper.unmount()
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    request.reject(new Error('late failure')); await loading; await flushPromises()
    expect(ctx.catalog.error.value).toBe('')
    expect(ctx.notify).not.toHaveBeenCalled()
  })
})
