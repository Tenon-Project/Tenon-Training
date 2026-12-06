import { describe, expect, it } from 'vitest'
import { usePipelineListDetails } from '../../frontend/composables/usePipelineListDetails.ts'
import type { TrainingHttpClient, TrainingRequestConfig, useTrainingApi } from '../../frontend/composables/useTrainingApi.ts'

function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function detail(pipeline = 'pipeline-a', project = 'project-a') {
  return { pipeline_id: pipeline, project_id: project, name: pipeline, description: '', version: 1,
    is_valid: true, validation_error: null, ready_to_run: false, created_at: null, updated_at: null,
    step_count: 0, trigger_mode: 'manual', latest_run_state: null, latest_run_at: null, owner_name: '', steps: [], edges: [] }
}
function run(pipeline = 'pipeline-a', project = 'project-a') {
  return { run_id: 'run-a', pipeline_id: pipeline, project_id: project, experiment_id: null,
    state: 'failed', started_at: null, finished_at: null, created_at: null }
}
function harness() {
  let scope: { pipelineId: string; projectId: string } | null = { pipelineId: 'pipeline-a', projectId: 'project-a' }
  const requests: Array<ReturnType<typeof deferred> & { config?: TrainingRequestConfig }> = []
  const client: TrainingHttpClient = {
    get: async <T>(_url: string, config?: TrainingRequestConfig) => {
      const request = { ...deferred(), config }; requests.push(request)
      return await request.promise as T
    },
    post: async <T>() => Promise.reject<T>(new Error('unexpected write')),
    put: async <T>() => Promise.reject<T>(new Error('unexpected write')),
    delete: async <T>() => Promise.reject<T>(new Error('unexpected write')),
  }
  const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async callback => callback(client)
  const state = usePipelineListDetails(apiCall, () => scope, { detail: () => 'detail-error', runs: () => 'runs-error' })
  return { state, requests, setScope: (next: typeof scope) => { scope = next } }
}
describe('流水线列表详情异步安全边界', () => {
  it('详情和运行记录独立加载，重复点击不重复发送', async () => {
    const { state, requests } = harness()
    const first = state.loadDetail(); const second = state.loadRuns()
    await state.loadDetail(); await state.loadRuns()
    expect(requests).toHaveLength(2)
    expect(requests[0]!.config?.timeout).toBe(15_000)
    requests[0]!.resolve(detail()); requests[1]!.resolve({ list: [run()] })
    await Promise.all([first, second])
    expect(state.detail.value?.pipeline_id).toBe('pipeline-a')
    expect(state.runs.value).toHaveLength(1)
    expect(state.detailLoading.value || state.runsLoading.value).toBe(false)
  })
  it('关闭中止传输，晚到成功或失败不重开详情和错误', async () => {
    const { state, requests, setScope } = harness()
    const first = state.loadDetail(); const second = state.loadRuns()
    state.clear(); setScope(null)
    expect((requests[0]!.config?.signal as AbortSignal).aborted).toBe(true)
    expect((requests[1]!.config?.signal as AbortSignal).aborted).toBe(true)
    requests[0]!.resolve(detail()); requests[1]!.reject(new Error('offline'))
    await Promise.all([first, second])
    expect(state.detail.value).toBeNull(); expect(state.runs.value).toEqual([])
    expect(state.detailError.value + state.runsError.value).toBe('')
  })
  it('A→B→A 交错请求也不接受上一轮 A 的响应', async () => {
    const { state, requests, setScope } = harness()
    const old = state.loadDetail()
    state.clear(); setScope({ pipelineId: 'pipeline-b', projectId: 'project-a' })
    const middle = state.loadDetail()
    state.clear(); setScope({ pipelineId: 'pipeline-a', projectId: 'project-a' })
    const latest = state.loadDetail()
    requests[2]!.resolve({ ...detail(), name: 'latest' }); await latest
    requests[0]!.resolve({ ...detail(), name: 'stale' }); requests[1]!.reject(new Error('stale-error'))
    await Promise.all([old, middle])
    expect(state.detail.value?.name).toBe('latest'); expect(state.detailError.value).toBe('')
  })
  it.each([['pipeline-b', 'project-a'], ['pipeline-a', 'project-b']])('拒绝错误归属 %s / %s 的详情与运行记录', async (pipeline, project) => {
    const { state, requests } = harness()
    const first = state.loadDetail(); const second = state.loadRuns()
    requests[0]!.resolve(detail(pipeline, project)); requests[1]!.resolve([run(pipeline, project)])
    await Promise.all([first, second])
    expect(state.detail.value).toBeNull(); expect(state.runs.value).toEqual([])
    expect(state.detailError.value).toBe('detail-error'); expect(state.runsError.value).toBe('runs-error')
  })
  it('失败可重试，旧错误立即清除，运行列表失败不抹掉已取得详情', async () => {
    const { state, requests } = harness()
    const first = state.loadDetail(); const second = state.loadRuns()
    requests[0]!.resolve(detail()); requests[1]!.reject(new Error('offline'))
    await Promise.all([first, second])
    expect(state.detail.value).not.toBeNull(); expect(state.runsError.value).toBe('runs-error')
    const retry = state.loadRuns()
    expect(state.runsError.value).toBe(''); expect(state.runsLoading.value).toBe(true)
    requests[2]!.resolve([]); await retry
    expect(state.runsLoading.value).toBe(false); expect(state.detail.value).not.toBeNull()
  })
})
