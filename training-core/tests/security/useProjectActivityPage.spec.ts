import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useProjectActivityPage } from '../../frontend/composables/useProjectActivityPage.ts'
import { parseProjectExperiment } from '../../frontend/composables/projectActivityPages.ts'

const get = vi.hoisted(() => vi.fn())
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ apiCall: (request: (client: { get: typeof get }) => Promise<unknown>) => request({ get }) }) }))
const pid = 'f0050000-0000-4000-8000-000000000001'
function row(n: number) { return { id: `f0050000-0000-4000-8000-${String(n).padStart(12, '0')}`, project_id: pid, name: `Experiment ${n}` } }
function response(page = 1, total = 12, size = 10) { return { list: Array.from({ length: Math.max(0, Math.min(size, total - (page - 1) * size)) }, (_, i) => row((page - 1) * size + i + 2)), total, pageSize: size, maxPage: Math.ceil(total / size), currentPage: total === 0 ? page : Math.min(page, Math.ceil(total / size)) } }
function harness() {
  const projectId = ref(pid), permitted = ref(true)
  let catalog!: ReturnType<typeof useProjectActivityPage<ReturnType<typeof parseProjectExperiment>>>
  const wrapper = mount(defineComponent({ setup() { catalog = useProjectActivityPage({ projectId, permitted, parseItem: parseProjectExperiment, endpoint: (id, page, size, sort, desc) => `${id}/${page}/${size}/${sort}/${desc}` }); return () => h('div') } }))
  return { catalog, projectId, permitted, wrapper }
}
beforeEach(() => { get.mockReset() })
describe('项目活动服务分页与读取边界', () => {
  it('同参数在途复用同一请求', async () => {
    let resolve: (value: unknown) => void = () => undefined
    get.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(), first = ctx.catalog.load(1), repeated = ctx.catalog.load(1)
    expect(repeated).toBe(first); expect(get).toHaveBeenCalledTimes(1)
    resolve(response()); await first; ctx.wrapper.unmount()
  })
  it('只读当前页，真实total及第一页概览保留，第二页不覆盖概览', async () => {
    get.mockResolvedValueOnce(response()).mockResolvedValueOnce(response(2))
    const ctx = harness(); await ctx.catalog.load(1)
    expect(ctx.catalog.total.value).toBe(12); expect(ctx.catalog.items.value).toHaveLength(10)
    const preview = ctx.catalog.preview.value
    await ctx.catalog.load(2); expect(ctx.catalog.items.value).toHaveLength(2); expect(ctx.catalog.preview.value).toBe(preview)
    expect(get).toHaveBeenCalledTimes(2); ctx.wrapper.unmount()
  })
  it('页长缩到五条不缩减已读取的概览样本', async () => {
    get.mockResolvedValueOnce(response(1, 8, 10)).mockResolvedValueOnce(response(1, 8, 5))
    const ctx = harness(); await ctx.catalog.load(); const preview = ctx.catalog.preview.value
    await ctx.catalog.load(1, 5); expect(ctx.catalog.items.value).toHaveLength(5); expect(ctx.catalog.preview.value).toBe(preview)
    ctx.wrapper.unmount()
  })
  it('末页消失时仅重读有效末页', async () => {
    get.mockImplementation(async (url: string) => response(Number(url.split('/')[1]), 12, Number(url.split('/')[2])))
    const ctx = harness(); await ctx.catalog.load(3)
    expect(ctx.catalog.page.value).toBe(2); expect(ctx.catalog.items.value).toHaveLength(2); expect(ctx.catalog.total.value).toBe(12); expect(ctx.catalog.requestedPage.value).toBe(3); expect(get).toHaveBeenCalledTimes(3)
    ctx.wrapper.unmount()
  })
  it.each([null, {}, { ...response(), total: '12' }, { ...response(), currentPage: 2 }, { ...response(1, 2), list: [row(2), { ...row(2), id: row(2).id.replaceAll('-', '').toUpperCase() }] }])('错误字段/重复集合%j不展示部分总数', async value => {
    get.mockResolvedValue(value); const ctx = harness(); await ctx.catalog.load()
    expect(ctx.catalog.readState.value).toBe('error'); expect(ctx.catalog.total.value).toBeNull(); expect(ctx.catalog.items.value).toEqual([])
    ctx.wrapper.unmount()
  })
  it.each([-1, '1', true, 1.5])('运行中任务计数非法值 %j 拒绝整页响应', async value => {
    get.mockResolvedValue({ ...response(1, 1), list: [{ ...row(2), running_job_count: value }] })
    const ctx = harness(); await ctx.catalog.load()
    expect(ctx.catalog.readState.value).toBe('error'); expect(ctx.catalog.total.value).toBeNull()
    ctx.wrapper.unmount()
  })
  it('合法运行中任务计数保留，缺省映射为空', async () => {
    get.mockResolvedValueOnce({ ...response(1, 2), list: [{ ...row(2), running_job_count: 2 }, row(3)] })
    const ctx = harness(); await ctx.catalog.load()
    expect(ctx.catalog.readState.value).toBe('available')
    expect(ctx.catalog.items.value.map(item => item.running_job_count)).toEqual([2, null])
    ctx.wrapper.unmount()
  })
  it('权限撤销再恢复中止在途请求，迟到内容不能回写', async () => {
    let resolve: (value: unknown) => void = () => undefined
    get.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(), task = ctx.catalog.load()
    const signal = get.mock.calls[0]![1].signal as AbortSignal
    ctx.permitted.value = false; ctx.permitted.value = true; expect(signal.aborted).toBe(true)
    resolve(response()); await task; expect(ctx.catalog.items.value).toEqual([]); expect(ctx.catalog.loading.value).toBe(false)
    ctx.wrapper.unmount()
  })
  it('跨项目响应失败并可重试，非法页长不破坏在途加载', async () => {
    get.mockResolvedValueOnce({ ...response(1, 1), list: [{ ...row(2), project_id: 'f0050000-0000-4000-8000-000000000333' }] }).mockResolvedValueOnce(response(1, 1))
    const ctx = harness(); await ctx.catalog.load(); expect(ctx.catalog.readState.value).toBe('error')
    await ctx.catalog.load(); expect(ctx.catalog.readState.value).toBe('available')
    await ctx.catalog.load(1, -1); expect(get).toHaveBeenCalledTimes(2)
    ctx.wrapper.unmount()
  })
  it('项目切换与卸载中止请求', async () => {
    get.mockImplementation(() => new Promise(() => undefined)); const ctx = harness()
    void ctx.catalog.load(); const first = get.mock.calls[0]![1].signal as AbortSignal
    ctx.projectId.value = 'another'; expect(first.aborted).toBe(true)
    void ctx.catalog.load(); const second = get.mock.calls[1]![1].signal as AbortSignal
    ctx.wrapper.unmount(); expect(second.aborted).toBe(true); await flushPromises()
  })
})
