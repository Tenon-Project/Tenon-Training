import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useExperimentCatalog } from '../../frontend/composables/useExperimentCatalog.ts'
import { parseExperimentDetail, parseExperimentJobPage } from '../../frontend/composables/experimentDetailParsers.ts'

const experiment = 'f0050000-0000-4000-8000-000000000001', second = 'f0050000-0000-4000-8000-000000000002', project = 'f0050000-0000-4000-8000-000000000003'
function detail(id = experiment) { return { id, project_id: project, name: 'ResNet-50', created_by_id: 1 } }
function job(index = 10, exp = experiment) { return { id: `f0050000-0000-4000-8000-${index.toString(16).padStart(12, '0')}`, experiment_id: exp, project_id: project, state: 'failed', can_archive: true, dataset_version_ids: [], dataset_version_labels: [], estimated_gpu_hours: '1.50' } }
function response(url: string) {
  if (url.includes('/jobs?')) { const id = new URLSearchParams(url.split('?')[1]).get('experiment_id') ?? experiment; return { list: [job(10, id)], maxPage: 1, currentPage: 1 } }
  if (url.includes('/projects/')) return { id: project, name: 'Project' }
  return detail(url.endsWith(second) ? second : experiment)
}
function deferred<T>() { let resolve!: (value: T) => void, reject!: (reason: unknown) => void; const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no }); return { promise, resolve, reject } }
function harness(get = vi.fn(async (url: string) => response(url)), readable = true) {
  const experimentId = ref(experiment), canReadJobs = ref(readable), selectedJobIds = ref<string[]>([])
  const onReset = vi.fn(), onLoaded = vi.fn(async () => undefined)
  let catalog!: ReturnType<typeof useExperimentCatalog>
  const wrapper = mount(defineComponent({ setup() { catalog = useExperimentCatalog({ experimentId, canReadJobs, selectedJobIds, onReset, onLoaded }); return () => h('div') } }), { global: { provide: { httpClient: { get } } } })
  return { wrapper, get, catalog, experimentId, canReadJobs, selectedJobIds }
}
describe('实验目录权限与类型化作用域', () => {
  it('仅实验读者不请求任务，元数据失败不阻断实验', async () => {
    const ctx = harness(vi.fn(async (url: string) => { if (url.includes('/projects/')) throw new Error('Unavailable'); return response(url) }), false)
    await ctx.catalog.load()
    expect(ctx.catalog.exp.value?.name).toBe('ResNet-50')
    expect(ctx.catalog.jobs.value).toEqual([])
    expect(ctx.get.mock.calls.some(([url]) => url.includes('/jobs?'))).toBe(false)
    ctx.wrapper.unmount()
  })
  it('接续200条分页，不以默认50条伪装整个实验', async () => {
    const ctx = harness(vi.fn(async (url: string) => {
      if (!url.includes('/jobs?')) return response(url)
      const page = Number(new URLSearchParams(url.split('?')[1]).get('page'))
      return { list: page === 1 ? Array.from({ length: 200 }, (_, i) => job(10 + i)) : [job(210)], maxPage: 2, currentPage: page }
    }))
    await ctx.catalog.load()
    expect(ctx.catalog.jobs.value).toHaveLength(201)
    expect(ctx.get.mock.calls.filter(([url]) => url.includes('/jobs?'))).toHaveLength(2)
    expect(ctx.catalog.loadError.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each([true, false])('旧实验迟到结果%s不覆盖新实验', async success => {
    const old = deferred<unknown>()
    const ctx = harness(vi.fn(url => url.endsWith(experiment) ? old.promise : Promise.resolve(response(url))))
    const pending = ctx.catalog.load(), signal = ctx.get.mock.calls[0]![1]!.signal as AbortSignal
    ctx.experimentId.value = second
    expect(signal.aborted).toBe(true)
    await ctx.catalog.load()
    if (success) old.resolve(detail())
    else old.reject(new Error('Old private error'))
    await pending
    expect(ctx.catalog.exp.value?.id).toBe(second)
    expect(ctx.catalog.jobs.value[0]?.experiment_id).toBe(second)
    expect(ctx.catalog.loadError.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each(['foreign', 'duplicate', 'missing-state', 'missing-permission', 'pagination-change'])('拒绝%s响应并保留真实失败', async mode => {
    const ctx = harness(vi.fn(async (url: string) => {
      if (!url.includes('/jobs?')) return response(url)
      if (mode === 'foreign') return { list: [job(10, second)], maxPage: 1, currentPage: 1 }
      if (mode === 'duplicate') return { list: [job(), { ...job(), id: job().id.replace(/-/g, '').toUpperCase() }], maxPage: 1, currentPage: 1 }
      if (mode === 'missing-state') return { list: [{ ...job(), state: undefined }], maxPage: 1, currentPage: 1 }
      if (mode === 'missing-permission') return { list: [{ ...job(), can_archive: undefined }], maxPage: 1, currentPage: 1 }
      const page = Number(new URLSearchParams(url.split('?')[1]).get('page'))
      return { list: page === 1 ? Array.from({ length: 200 }, (_, i) => job(10 + i)) : [job(210)], maxPage: page === 1 ? 2 : 1, currentPage: page }
    }))
    await ctx.catalog.load()
    expect(ctx.catalog.exp.value).toBeNull()
    expect(ctx.catalog.jobs.value).toEqual([])
    expect(ctx.catalog.loadError.value).toBe('实验加载失败，请重试')
    ctx.wrapper.unmount()
  })
  it('任务权限撤销时取消旧读取，不保留旧任务', async () => {
    const old = deferred<unknown>()
    const ctx = harness(vi.fn(url => url.includes('/jobs?') ? old.promise : Promise.resolve(response(url))))
    const pending = ctx.catalog.load()
    await flushPromises()
    ctx.canReadJobs.value = false
    await flushPromises()
    old.resolve({ list: [job()], maxPage: 1, currentPage: 1 })
    await pending
    expect(ctx.catalog.jobs.value).toEqual([])
    expect(ctx.catalog.exp.value?.id).toBe(experiment)
    ctx.wrapper.unmount()
  })
  it('卸载后读取取消且迟到结果不写状态', async () => {
    const old = deferred<unknown>(), ctx = harness(vi.fn(() => old.promise))
    const pending = ctx.catalog.load()
    const signal = ctx.get.mock.calls[0]![1]!.signal as AbortSignal
    ctx.wrapper.unmount()
    expect(signal.aborted).toBe(true)
    old.resolve(detail()); await pending
    expect(ctx.catalog.exp.value).toBeNull()
  })
  it('解析器拒绝无效类型、状态、身份和超界分页', () => {
    expect(() => parseExperimentDetail({ ...detail(), name: {} }, experiment)).toThrow()
    expect(() => parseExperimentDetail({ ...detail(), created_by_id: true }, experiment)).toThrow()
    expect(() => parseExperimentJobPage({ list: [job()], maxPage: 51, currentPage: 1 }, experiment, project, 1)).toThrow()
    expect(() => parseExperimentJobPage({ list: [{ ...job(), state: 'future', can_archive: true }], maxPage: 1, currentPage: 1 }, experiment, project, 1)).toThrow()
    expect(() => parseExperimentJobPage({ list: [job()], maxPage: 0, currentPage: 1 }, experiment, project, 1)).toThrow()
    expect(() => parseExperimentJobPage({ list: [job()], maxPage: 2, currentPage: 1 }, experiment, project, 1)).toThrow()
    expect(() => parseExperimentJobPage({ list: [], maxPage: 3, currentPage: 2 }, experiment, project, 2)).toThrow()
    expect(parseExperimentJobPage({ list: [{ ...job(), state: 'dispatching', can_archive: false }], maxPage: 1, currentPage: 1 }, experiment, project, 1).list[0]?.state).toBe('dispatching')
  })
})
