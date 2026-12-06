import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useExperimentAnalysis } from '../../frontend/composables/useExperimentAnalysis.ts'

const experiment = 'f0050000-0000-4000-8000-000000000001', job = 'f0050000-0000-4000-8000-000000000002'
interface Analysis { selected_job_ids: string[]; marker: number }
function deferred<T>() { let resolve!: (value: T) => void, reject!: (reason: unknown) => void; const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no }); return { promise, resolve, reject } }
function harness(post = vi.fn().mockResolvedValue({ selected_job_ids: [job], marker: 1 })) {
  const experimentId = ref(experiment), canReadJobs = ref(true), canReadTracking = ref(true), selectedIds = ref([job]), metricFilter = ref('loss'), ready = ref(true)
  let generation = 0, operation!: ReturnType<typeof useExperimentAnalysis<Analysis>>
  const wrapper = mount(defineComponent({ setup() { operation = useExperimentAnalysis<Analysis>({ experimentId, canReadJobs, canReadTracking, selectedIds, metricFilter, ready, generation: () => generation }); return () => h('div') } }), { global: { provide: { httpClient: { post } } } })
  return { wrapper, post, operation, experimentId, canReadJobs, canReadTracking, selectedIds, metricFilter, ready, invalidate: () => { generation++; operation.resetAnalysis() } }
}
describe('实验分析迟到权限与真实错误', () => {
  it('在途去重并保留原参数和AbortSignal', async () => {
    const request = deferred<Analysis>(), ctx = harness(vi.fn().mockReturnValue(request.promise))
    const pending = ctx.operation.loadAnalysis()
    await ctx.operation.loadAnalysis()
    expect(ctx.post).toHaveBeenCalledTimes(1)
    expect(ctx.post.mock.calls[0]?.[1]).toEqual({ job_ids: [job], metric_names: ['loss'], max_points_per_series: 200 })
    expect(ctx.post.mock.calls[0]?.[2].signal).toBeInstanceOf(AbortSignal)
    request.resolve({ selected_job_ids: [job], marker: 1 }); await pending
    expect(ctx.operation.analysis.value?.marker).toBe(1)
    ctx.wrapper.unmount()
  })
  it.each(['resolve-before-restore', 'resolve-after-restore', 'reject-before-restore'])('追踪撤权%s不永久加载或权限ABA写回', async mode => {
    const request = deferred<Analysis>(), ctx = harness(vi.fn().mockReturnValue(request.promise))
    const pending = ctx.operation.loadAnalysis()
    const signal = ctx.post.mock.calls[0]![2]!.signal as AbortSignal
    ctx.canReadTracking.value = false
    expect(signal.aborted).toBe(true)
    expect(ctx.operation.analysisLoading.value).toBe(false)
    if (mode === 'resolve-after-restore') ctx.canReadTracking.value = true
    if (mode === 'reject-before-restore') request.reject(new Error('Old private failure'))
    else request.resolve({ selected_job_ids: [job], marker: 9 })
    await pending
    ctx.canReadTracking.value = true
    expect(ctx.operation.analysis.value).toBeNull()
    expect(ctx.operation.analysisLoading.value).toBe(false)
    expect(ctx.operation.analysisError.value).toBe('')
    ctx.wrapper.unmount()
  })
  it('当前失败清旧结果并显示本地化错误，可重试', async () => {
    const post = vi.fn().mockResolvedValueOnce({ selected_job_ids: [job], marker: 1 }).mockRejectedValueOnce(new Error('Sensitive failure')).mockResolvedValue({ selected_job_ids: [job], marker: 2 })
    const ctx = harness(post)
    await ctx.operation.loadAnalysis()
    await ctx.operation.loadAnalysis()
    expect(ctx.operation.analysis.value).toBeNull()
    expect(ctx.operation.analysisError.value).toBe('实验分析加载失败，请重试')
    expect(ctx.operation.analysisLoading.value).toBe(false)
    await ctx.operation.loadAnalysis()
    expect(ctx.operation.analysis.value?.marker).toBe(2)
    expect(ctx.operation.analysisError.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each(['selection', 'filter', 'readiness', 'scope', 'unmount'])('%s变化取消旧请求并清理状态', async change => {
    const request = deferred<Analysis>(), ctx = harness(vi.fn().mockReturnValue(request.promise))
    const pending = ctx.operation.loadAnalysis()
    await flushPromises()
    if (change === 'selection') ctx.selectedIds.value = []
    if (change === 'filter') ctx.metricFilter.value = 'accuracy'
    if (change === 'readiness') ctx.ready.value = false
    if (change === 'scope') ctx.invalidate()
    if (change === 'unmount') ctx.wrapper.unmount()
    request.resolve({ selected_job_ids: [job], marker: 9 }); await pending
    expect(ctx.operation.analysis.value).toBeNull()
    expect(ctx.operation.analysisLoading.value).toBe(false)
    expect(ctx.operation.analysisError.value).toBe('')
    if (change !== 'unmount') ctx.wrapper.unmount()
  })
  it('不接受错误任务集合或空客户端响应', async () => {
    const ctx = harness(vi.fn().mockResolvedValue({ selected_job_ids: [experiment], marker: 1 }))
    await ctx.operation.loadAnalysis()
    expect(ctx.operation.analysis.value).toBeNull()
    expect(ctx.operation.analysisError.value).toBe('实验分析加载失败，请重试')
    ctx.wrapper.unmount()
  })
})
