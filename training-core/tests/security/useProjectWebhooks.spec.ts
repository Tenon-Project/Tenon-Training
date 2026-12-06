import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useProjectWebhooks } from '../../frontend/composables/useProjectWebhooks.ts'
const { get, post, confirm, success } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), confirm: vi.fn(), success: vi.fn() }))
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ confirm, showSuccess: success, apiCall: (fn: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => fn({ get, post }) }) }))
vi.mock('../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
const project = 'f0050000-0000-4000-8000-000000000001', id = 'f0050000-0000-4000-8000-000000000002'
const row = { id, project_id: project, name: 'Webhook', url: 'https://example.com/hook', events: ['job.failed'], enabled: false, created_by_id: 1, created_at: null, updated_at: null, last_delivered_at: null, last_error: '', failure_count: 0, dlq_at: null }
function harness() {
  const projectId = ref(project), ready = ref(true), active = ref(true)
  let manager!: ReturnType<typeof useProjectWebhooks>
  const wrapper = mount(defineComponent({ setup() { manager = useProjectWebhooks({ projectId, ready, active }); return () => h('div') } }))
  return { manager, wrapper, projectId, ready, active }
}
beforeEach(() => { get.mockReset().mockResolvedValue({ list: [row] }); post.mockReset(); confirm.mockReset().mockResolvedValue(true); success.mockReset() })
describe('项目Webhook读取/操作边界', () => {
  it('已派发开关写不因Tab切换取消，服务端完成后才读取新状态', async () => {
    let server = { ...row }, commit!: () => void
    get.mockImplementation(async () => ({ list: [server] }))
    post.mockImplementation((_url, _body, config) => new Promise((resolve, reject) => {
      config.signal.addEventListener('abort', () => reject(new Error('aborted')))
      commit = () => { server = { ...row, enabled: true }; resolve(server) }
    }))
    const ctx = harness(); await flushPromises(); const pending = ctx.manager.toggle(id)
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1); expect(ctx.manager.busy.value).toBe(true)
    commit(); await pending; await flushPromises()
    expect(ctx.manager.items.value[0]!.enabled).toBe(true)
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(2); expect(success).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it.each(['empty', 'error'])('完成的%s读取不因Tab往返再次请求', async mode => {
    if (mode === 'empty') get.mockResolvedValueOnce({ list: [] })
    else get.mockRejectedValueOnce(new Error('offline'))
    const ctx = harness(); await flushPromises()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(ctx.manager.state.value).toBe(mode === 'empty' ? 'available' : 'error')
    ctx.wrapper.unmount()
  })
  it('已读列表在同项目往返不重新请求，写权限仍受active限制', async () => {
    const ctx = harness(); await flushPromises()
    ctx.active.value = false; expect(ctx.manager.canWrite.value).toBe(false)
    ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(ctx.manager.items.value).toHaveLength(1)
    await ctx.manager.load(); expect(get).toHaveBeenCalledTimes(2)
    ctx.wrapper.unmount()
  })

  it('刷新中的旧列表在Tab往返后不能替代新列表', async () => {
    const ctx = harness(); await flushPromises()
    let complete!: (value: unknown) => void
    get.mockImplementationOnce(() => new Promise(done => { complete = done }))
    const pending = ctx.manager.load()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(3)
    complete({ list: [] }); await pending
    expect(ctx.manager.items.value).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it.each([null, {}, { list: [row, row] }, { list: [{ ...row, project_id: 'f0050000-0000-4000-8000-000000000099' }] }, { list: [{ ...row, events: ['unknown'] }] }])('坏响应%j不冒充空集合', async value => {
    get.mockResolvedValue(value); const ctx = harness(); await flushPromises(); expect(ctx.manager.state.value).toBe('error'); expect(ctx.manager.items.value).toEqual([]); await ctx.manager.toggle(id); expect(post).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('403/真实空/失败重试分离', async () => {
    get.mockRejectedValueOnce({ status: 403 }); const ctx = harness(); await flushPromises(); expect(ctx.manager.state.value).toBe('forbidden')
    get.mockResolvedValueOnce({ list: [] }); await ctx.manager.load(); expect(ctx.manager.state.value).toBe('available')
    get.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.load(); expect(ctx.manager.state.value).toBe('error'); await ctx.manager.load(); expect(ctx.manager.items.value).toHaveLength(1); ctx.wrapper.unmount()
  })
  it('删除取消无POST，确认后要求匹配资源响应', async () => {
    const ctx = harness(); await flushPromises(); confirm.mockResolvedValueOnce(false); await ctx.manager.remove(id); expect(post).not.toHaveBeenCalled()
    post.mockResolvedValueOnce({ deleted: true, webhook_id: 'f0050000-0000-4000-8000-000000000099' }); await ctx.manager.remove(id); expect(ctx.manager.items.value).toHaveLength(1); expect(success).not.toHaveBeenCalled()
    post.mockResolvedValueOnce({ deleted: false, webhook_id: id }); await ctx.manager.remove(id); expect(ctx.manager.items.value).toEqual([]); ctx.wrapper.unmount()
  })
  it('确认期间重复点击去重并在撤权后不派发', async () => {
    let resolve!: (value: boolean) => void; confirm.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); const task = ctx.manager.remove(id); await ctx.manager.remove(id); expect(confirm).toHaveBeenCalledTimes(1)
    ctx.ready.value = false; resolve(true); await task; expect(post).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('启停失败保留真实状态，响应scope或enabled不符不成功', async () => {
    const ctx = harness(); await flushPromises(); post.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.toggle(id); expect(ctx.manager.items.value[0]!.enabled).toBe(false)
    post.mockResolvedValueOnce(row); await ctx.manager.toggle(id); expect(ctx.manager.writeError.value).toBe(true)
    post.mockResolvedValueOnce({ ...row, enabled: true }); await ctx.manager.toggle(id); expect(ctx.manager.items.value[0]!.enabled).toBe(true); ctx.wrapper.unmount()
  })
  it('创建失败重试复用幂等键，成功去重资源，非法URL不提交', async () => {
    get.mockResolvedValue({ list: [] }); const ctx = harness(); await flushPromises()
    ctx.manager.form.value.url = 'http://127.0.0.1/hook'; await ctx.manager.create(); expect(post).not.toHaveBeenCalled()
    ctx.manager.form.value.url = row.url; await ctx.manager.create(); expect(post).not.toHaveBeenCalled()
    ctx.manager.form.value.name = ' '; await ctx.manager.create(); expect(post).not.toHaveBeenCalled()
    ctx.manager.form.value.name = row.name; ctx.manager.form.value.enabled = false; post.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.create()
    const key = post.mock.calls[0]![2].headers['Idempotency-Key']; post.mockResolvedValueOnce(row); await ctx.manager.create()
    expect(post.mock.calls[1]![2].headers['Idempotency-Key']).toBe(key); expect(ctx.manager.items.value).toHaveLength(1); ctx.wrapper.unmount()
  })
  it('项目与权限ABA/卸载中断GET，迟到行不回写', async () => {
    const pending: Array<(value: unknown) => void> = []; get.mockImplementation(() => new Promise(resolve => pending.push(resolve)))
    const ctx = harness(), signal = get.mock.calls[0]![1].signal as AbortSignal
    ctx.projectId.value = 'other'; ctx.projectId.value = project; ctx.ready.value = false; ctx.ready.value = true
    expect(signal.aborted).toBe(true); pending[0]!({ list: [row] }); await flushPromises(); expect(ctx.manager.items.value).toEqual([])
    const lastSignal = get.mock.calls[3]![1].signal as AbortSignal; ctx.wrapper.unmount(); expect(lastSignal.aborted).toBe(true); pending[3]!({ list: [row] }); await flushPromises(); expect(ctx.manager.items.value).toEqual([])
  })
  it('在途写离页重入维持锁，旧写结束后补读无迟到成功', async () => {
    let resolve!: (value: unknown) => void; post.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); const task = ctx.manager.toggle(id); ctx.active.value = false; ctx.active.value = true
    expect((post.mock.calls[0]![2].signal as AbortSignal).aborted).toBe(false); await ctx.manager.toggle(id); expect(post).toHaveBeenCalledTimes(1)
    resolve({ ...row, enabled: true }); await task; await flushPromises(); expect(get).toHaveBeenCalledTimes(2); expect(success).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
})
