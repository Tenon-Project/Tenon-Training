import { mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useTrainingApi } from '../../../frontend/composables/useTrainingApi.ts'
import { useHpoStudyDetails } from '../../../frontend/composables/useHpoStudyDetails.ts'
import type { HpoStudy } from '../../../frontend/types/hpo.ts'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const a = 'c0d1e2f3-a4b5-4678-9012-abcdef123414'
const b = '94802e79-a693-4351-9603-b4a8975eaca1'
function study(id = a, projectId = project): HpoStudy {
  return { id, project_id: projectId, experiment_id: b, name: '优化任务', state: 'draft', strategy: 'random', direction: 'minimize', objective_metric: 'loss', max_trials: 10, max_concurrent_trials: 1, search_space: {}, job_template: {}, asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100 }
}
function trial(studyId = a, projectId = project) {
  return { id: b, study_id: studyId, project_id: projectId, trial_no: 1, state: 'completed', params: {}, objective_value: 0.1 }
}
function deferred() {
  let resolve!: (value: unknown) => void
  const promise = new Promise<unknown>(yes => { resolve = yes })
  return { promise, resolve }
}
function harness(get: ReturnType<typeof vi.fn>) {
  const active = ref<HpoStudy | null>(study())
  const notify = vi.fn()
  let detail!: ReturnType<typeof useHpoStudyDetails>
  const wrapper = mount(defineComponent({ setup() { detail = useHpoStudyDetails(useTrainingApi().apiCall, () => active.value, { detail: () => 'detail-unavailable', trials: () => 'trials-unavailable' }); return () => h('div') } }), { global: { provide: { httpClient: { get }, pluginFrontendHost: { notify } } } })
  return { active, detail, wrapper, notify }
}
describe('HPO详情与Trial受权读取', () => {
  it('同资源详情在途去重并传递传输期限和取消信号', async () => {
    const request = deferred()
    const get = vi.fn().mockReturnValueOnce(request.promise).mockResolvedValueOnce([])
    const ctx = harness(get)
    const first = ctx.detail.load(study())
    expect(ctx.detail.load(study())).toBe(first)
    expect(get).toHaveBeenCalledTimes(1)
    expect(get.mock.calls[0][1].timeout).toBe(15_000)
    request.resolve(study()); await first
    expect(get).toHaveBeenCalledTimes(2)
    expect(ctx.detail.detailError.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each([study(b), study(a, b)])('拒绝错误详情归属且不读取Trial', async response => {
    const get = vi.fn().mockResolvedValue(response)
    const ctx = harness(get)
    await ctx.detail.load(study())
    expect(ctx.detail.detailError.value).toBe('detail-unavailable')
    expect(get).toHaveBeenCalledTimes(1)
    expect(ctx.detail.trials.value).toEqual([])
    ctx.wrapper.unmount()
  })
  it('关闭中止在途请求，迟到结果不能复活详情或产生通知', async () => {
    const request = deferred()
    const get = vi.fn(() => request.promise)
    const ctx = harness(get)
    const pending = ctx.detail.load(study())
    ctx.active.value = null; ctx.detail.clear()
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    request.resolve(study()); await pending
    expect(ctx.detail.selectedStudy.value).toBeNull()
    expect(ctx.detail.detailLoading.value).toBe(false)
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('A到B到A交错回复不覆盖最新A的loading和实值', async () => {
    const old = deferred(), middle = deferred(), latest = deferred()
    const get = vi.fn().mockReturnValueOnce(old.promise).mockReturnValueOnce(middle.promise).mockReturnValueOnce(latest.promise).mockResolvedValueOnce([])
    const ctx = harness(get)
    const p1 = ctx.detail.load(study())
    ctx.active.value = study(b); const p2 = ctx.detail.load(study(b))
    ctx.active.value = study(); const p3 = ctx.detail.load(study())
    old.resolve({ ...study(), name: '旧A' }); await p1
    middle.resolve(study(b)); await p2
    expect(ctx.detail.detailLoading.value).toBe(true)
    latest.resolve({ ...study(), name: '新A' }); await p3
    expect(ctx.detail.selectedStudy.value?.name).toBe('新A')
    expect(ctx.detail.detailLoading.value).toBe(false)
    ctx.wrapper.unmount()
  })
  it.each([[trial(b)], [trial(a, b)], [trial(), trial()]])('Trial错Study/项目/重复ID只使Trial失败，可独立重试', async rows => {
    const get = vi.fn().mockResolvedValueOnce(study()).mockResolvedValueOnce(rows).mockResolvedValueOnce([trial()])
    const ctx = harness(get)
    await ctx.detail.load(study())
    expect(ctx.detail.detailError.value).toBe('')
    expect(ctx.detail.trialsError.value).toBe('trials-unavailable')
    expect(ctx.detail.selectedStudy.value?.id).toBe(a)
    await ctx.detail.loadTrials()
    expect(ctx.detail.trialsError.value).toBe('')
    expect(ctx.detail.trials.value).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('服务失败显示本地化消息，重试恢复，不回显内部错误', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('secret=private')).mockResolvedValueOnce(study()).mockResolvedValueOnce([])
    const ctx = harness(get)
    await ctx.detail.load(study())
    expect(ctx.detail.detailError.value).toBe('detail-unavailable')
    await ctx.detail.load(study())
    expect(ctx.detail.detailError.value).toBe('')
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
})
