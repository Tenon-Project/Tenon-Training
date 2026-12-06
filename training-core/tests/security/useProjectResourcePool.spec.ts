import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useProjectResourcePool } from '../../frontend/composables/useProjectResourcePool.ts'
import { parseProjectResourcePoolOptions } from '../../frontend/composables/projectResourcePool.ts'

const { get, post, success } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), success: vi.fn() }))
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ showSuccess: success, apiCall: (request: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => request({ get, post }) }) }))
vi.mock('../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
const project = 'f0050000-0000-4000-8000-000000000001'
const pool = { slug: 'inventory', name: 'Inventory', enabled: true, accelerator_backend: 'cuda', vendor: 'nvidia' }
function harness() {
  const projectId = ref(project), ready = ref(true), active = ref(true), binding = ref<{ slug: string; name: string } | null>(null)
  const updated = vi.fn(value => { binding.value = value })
  let manager!: ReturnType<typeof useProjectResourcePool>
  const wrapper = mount(defineComponent({ setup() { manager = useProjectResourcePool({ projectId, ready, active, binding, updated }); return () => h('div') } }))
  return { manager, projectId, ready, active, binding, updated, wrapper }
}
beforeEach(() => { get.mockReset().mockImplementation(async (url: string) => url.includes('resource-pool-options') ? { list: [pool] } : { id: project, default_resource_pool: null }); post.mockReset().mockResolvedValue({ id: project, default_resource_pool: pool }); success.mockReset() })
describe('项目资源池读取与绑定边界', () => {
  it('已派发绑定写不因Tab切换提前结束，对账读取提交后的绑定', async () => {
    let serverBinding: { slug: string; name: string } | null = null, commit!: () => void
    get.mockImplementation(async (url: string) => url.includes('resource-pool-options') ? { list: [pool] } : { id: project, default_resource_pool: serverBinding })
    post.mockImplementation((_url, _body, config) => new Promise((resolve, reject) => {
      config.signal.addEventListener('abort', () => reject(new Error('aborted')))
      commit = () => { serverBinding = { slug: pool.slug, name: pool.name }; resolve({ id: project, default_resource_pool: serverBinding }) }
    }))
    const ctx = harness(); await flushPromises(); ctx.manager.selected.value = pool.slug
    const pending = ctx.manager.save()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(2); expect(ctx.manager.saving.value).toBe(true)
    commit(); await pending; await flushPromises()
    expect(ctx.manager.selected.value).toBe(pool.slug)
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(4); expect(success).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it.each(['empty', 'error'])('完成的%s读取不因Tab往返再次请求', async mode => {
    if (mode === 'empty') get.mockResolvedValueOnce({ list: [] })
    else get.mockRejectedValueOnce(new Error('offline'))
    const ctx = harness(); await flushPromises(); const count = get.mock.calls.length
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(count)
    expect(ctx.manager.state.value).toBe(mode === 'empty' ? 'available' : 'error')
    ctx.wrapper.unmount()
  })
  it('往返保留资源选项和未保存选择，不重复读取；显式刷新仍生效', async () => {
    const ctx = harness(); await flushPromises()
    ctx.manager.selected.value = pool.slug
    ctx.active.value = false; expect(ctx.manager.canSave.value).toBe(false)
    ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(ctx.manager.selected.value).toBe(pool.slug)
    expect(ctx.manager.pools.value).toHaveLength(1)
    await ctx.manager.load(); expect(get).toHaveBeenCalledTimes(4)
    ctx.wrapper.unmount()
  })

  it('刷新中的旧读取在Tab往返后不覆盖新库存', async () => {
    const ctx = harness(); await flushPromises()
    let complete!: (value: unknown) => void
    get.mockImplementationOnce(() => new Promise(done => { complete = done }))
    const pending = ctx.manager.load()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    complete({ list: [] }); await pending
    expect(ctx.manager.pools.value).toHaveLength(1)
    expect(get).toHaveBeenCalledTimes(5)
    ctx.wrapper.unmount()
  })
  it('只能保存真实可用选项并仅回传绑定，支持清空解绑', async () => {
    const ctx = harness(); await flushPromises(); expect(ctx.manager.canSave.value).toBe(false)
    ctx.manager.selected.value = 'unknown'; await ctx.manager.save(); expect(post).not.toHaveBeenCalled()
    ctx.manager.selected.value = pool.slug; await ctx.manager.save()
    expect(post.mock.calls[0]![1]).toEqual({ slug: pool.slug }); expect(ctx.updated).toHaveBeenCalledWith({ slug: pool.slug, name: pool.name })
    expect(ctx.manager.canSave.value).toBe(false); ctx.manager.selected.value = null
    post.mockResolvedValueOnce({ id: project, default_resource_pool: null }); await ctx.manager.save()
    expect(post.mock.calls[1]![1]).toEqual({ slug: null }); expect(ctx.binding.value).toBeNull(); ctx.wrapper.unmount()
  })
  it.each([null, {}, { list: [pool, pool] }, { list: [{ ...pool, enabled: 'yes' }] }, { list: [{ ...pool, slug: '../pool' }] }])('坏集合%j不是空库存', async value => {
    get.mockResolvedValue(value); const ctx = harness(); await flushPromises()
    expect(ctx.manager.state.value).toBe('error'); expect(ctx.manager.pools.value).toEqual([]); ctx.manager.selected.value = pool.slug
    await ctx.manager.save(); expect(post).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('成功空库存与403、网络失败分开，重试可恢复', async () => {
    get.mockResolvedValueOnce({ list: [] }); const ctx = harness(); await flushPromises(); expect(ctx.manager.state.value).toBe('available')
    get.mockRejectedValueOnce({ status: 403 }); await ctx.manager.load(); expect(ctx.manager.state.value).toBe('forbidden')
    get.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.load(); expect(ctx.manager.state.value).toBe('error')
    await ctx.manager.load(); expect(ctx.manager.pools.value).toHaveLength(1); ctx.wrapper.unmount()
  })
  it('停用选项验证后筛掉，坏行仍整组失败', () => {
    expect(parseProjectResourcePoolOptions({ list: [{ ...pool, enabled: false }] })).toEqual([])
    expect(() => parseProjectResourcePoolOptions({ list: [{ ...pool, enabled: false, name: 5 }] })).toThrow()
  })
  it('项目/权限ABA与卸载中止GET且不回写旧集合', async () => {
    const pending: Array<(value: unknown) => void> = []
    get.mockImplementation(() => new Promise(resolve => pending.push(resolve)))
    const ctx = harness(); const first = get.mock.calls[0]![1].signal as AbortSignal
    await ctx.manager.load(); expect(get).toHaveBeenCalledTimes(1)
    ctx.projectId.value = 'another'; ctx.projectId.value = project; ctx.ready.value = false; ctx.ready.value = true
    expect(first.aborted).toBe(true); pending[0]!({ list: [pool] }); await flushPromises(); expect(ctx.manager.pools.value).toEqual([])
    const last = get.mock.calls[3]![1].signal as AbortSignal; ctx.wrapper.unmount(); expect(last.aborted).toBe(true)
    pending[3]!({ list: [pool] }); await flushPromises(); expect(ctx.manager.pools.value).toEqual([])
  })
  it('保存失败保留选择，可重试；空或跨项目响应不报成功', async () => {
    const ctx = harness(); await flushPromises(); ctx.manager.selected.value = pool.slug
    post.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.save(); expect(ctx.manager.selected.value).toBe(pool.slug); expect(ctx.manager.saveError.value).toBe(true)
    post.mockResolvedValueOnce(null); await ctx.manager.save()
    post.mockResolvedValueOnce({ id: 'f0050000-0000-4000-8000-000000000099', default_resource_pool: pool }); await ctx.manager.save()
    expect(ctx.updated).not.toHaveBeenCalled(); expect(success).not.toHaveBeenCalled(); await ctx.manager.save(); expect(ctx.updated).toHaveBeenCalledTimes(1); ctx.wrapper.unmount()
  })
  it('在途POST离页重入保留写锁，中止旧响应后重新读取', async () => {
    let resolve!: (value: unknown) => void; post.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); ctx.manager.selected.value = pool.slug; const task = ctx.manager.save()
    await ctx.manager.save(); expect(post).toHaveBeenCalledTimes(1); ctx.active.value = false; ctx.active.value = true
    expect((post.mock.calls[0]![2].signal as AbortSignal).aborted).toBe(false); expect(ctx.manager.saving.value).toBe(true)
    await ctx.manager.save(); expect(post).toHaveBeenCalledTimes(1); resolve({ id: project, default_resource_pool: pool }); await task; await flushPromises()
    expect(success).not.toHaveBeenCalled(); expect(ctx.updated).not.toHaveBeenCalled(); expect(get).toHaveBeenCalledTimes(4); expect(ctx.manager.selected.value).toBeNull(); ctx.wrapper.unmount()
  })
  it('组件卸载重建以新项目详情恢复绑定，不依赖旧父页快照', async () => {
    const first = harness(); await flushPromises(); first.wrapper.unmount()
    get.mockImplementation(async (url: string) => url.includes('resource-pool-options') ? { list: [pool] } : { id: project, default_resource_pool: pool })
    const next = harness(); await flushPromises()
    expect(next.updated).toHaveBeenCalledWith({ slug: pool.slug, name: pool.name }); expect(next.manager.selected.value).toBe(pool.slug); next.wrapper.unmount()
  })
})
