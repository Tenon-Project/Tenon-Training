import { mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useHpoExperimentOptions } from '../../../frontend/composables/useHpoExperimentOptions.ts'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const other = '94802e79-a693-4351-9603-b4a8975eaca1'
function item(index = 1, scope = project) { return { id: `10000000-0000-0000-0000-${String(index).padStart(12, '0')}`, project_id: scope, name: `实验-${index}` } }
function page(list: unknown[], currentPage = 1, maxPage = 1) { return { list, currentPage, maxPage } }
function deferred() { let resolve!: (value: unknown) => void; const promise = new Promise<unknown>(yes => { resolve = yes }); return { resolve, promise } }
function harness(get: ReturnType<typeof vi.fn>) {
  const projectId = ref(project)
  const notify = vi.fn()
  let options!: ReturnType<typeof useHpoExperimentOptions>
  const wrapper = mount(defineComponent({ setup() { options = useHpoExperimentOptions(projectId); return () => h('div') } }), {
    global: { provide: { httpClient: { get }, pluginFrontendHost: { notify } } },
  })
  return { wrapper, options, projectId, notify }
}
describe('HPO实验选项', () => {
  it('加载全部有界分页，最后一页实验可选', async () => {
    const get = vi.fn().mockResolvedValueOnce(page(Array.from({ length: 200 }, (_, i) => item(i)), 1, 2)).mockResolvedValueOnce(page([item(200)], 2, 2))
    const ctx = harness(get)
    await ctx.options.load()
    expect(ctx.options.options.value).toHaveLength(201)
    expect(ctx.options.options.value[200].name).toBe('实验-200')
    expect(get.mock.calls[1][0]).toContain('page=2&pageSize=200')
    ctx.wrapper.unmount()
  })
  it('切项目丢弃并中止旧回复，新loading不受影响', async () => {
    const a = deferred(); const b = deferred()
    const get = vi.fn().mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const ctx = harness(get)
    const first = ctx.options.load()
    ctx.projectId.value = other
    const second = ctx.options.load()
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    a.resolve(page([item()])); await first
    expect(ctx.options.loading.value).toBe(true)
    b.resolve(page([item(1, other)])); await second
    expect(ctx.options.options.value[0].name).toBe('实验-1')
    ctx.wrapper.unmount()
  })
  it.each([page([item(1, other)]), page([item(), item()]), page([item()], 2), page([item()], 1, 2), page([], 1, 51), { list: null }])('错scope、重复、错页或未完整结果不是空态', async value => {
    const ctx = harness(vi.fn().mockResolvedValue(value))
    await ctx.options.load()
    expect(ctx.options.options.value).toEqual([])
    expect(ctx.options.error.value).toBeTruthy()
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('同项目在途去重，卸载取消并忽略晚到响应', async () => {
    const request = deferred()
    const get = vi.fn(() => request.promise)
    const ctx = harness(get)
    const first = ctx.options.load(); const repeated = ctx.options.load()
    expect(first).toBe(repeated)
    expect(get).toHaveBeenCalledTimes(1)
    ctx.wrapper.unmount()
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    request.resolve(page([item()])); await first
    expect(ctx.options.options.value).toEqual([])
  })
  it('真实空页可呈现，网络失败后重试恢复', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('private')).mockResolvedValueOnce(page([], 1, 0))
    const ctx = harness(get)
    await ctx.options.load()
    expect(ctx.options.error.value).not.toContain('private')
    await ctx.options.load()
    expect(ctx.options.error.value).toBe('')
    expect(ctx.options.options.value).toEqual([])
    ctx.wrapper.unmount()
  })
})
