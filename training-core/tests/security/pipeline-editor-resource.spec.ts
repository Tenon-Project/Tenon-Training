import { afterEach, describe, expect, it, vi } from 'vitest'
import { usePipelineEditorResource } from '../../frontend/composables/usePipelineEditorResource.ts'
import type { TrainingHttpClient, TrainingRequestConfig, useTrainingApi } from '../../frontend/composables/useTrainingApi.ts'

const firstId = '34f1063b-3e09-4d8c-a150-397a7b9ddd02'
const secondId = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
function detail(id = firstId) {
  return { pipeline_id: id, project_id: 'project-a', name: 'pipeline', description: '', version: 1,
    is_valid: true, validation_error: null, ready_to_run: false, created_at: null, updated_at: null,
    step_count: 0, trigger_mode: 'manual', latest_run_state: null, latest_run_at: null, owner_name: '', steps: [], edges: [] }
}
function harness() {
  let id = firstId
  const requests: Array<{ resolve: (value: unknown) => void; reject: (reason: unknown) => void; config?: TrainingRequestConfig }> = []
  const client: TrainingHttpClient = {
    get: async <T>(_url: string, config?: TrainingRequestConfig) => await new Promise<unknown>((resolve, reject) => {
      requests.push({ resolve, reject, config })
      const signal = config?.signal as AbortSignal
      signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true })
    }) as T,
    post: async <T>() => Promise.reject<T>(new Error('unexpected write')),
    put: async <T>() => Promise.reject<T>(new Error('unexpected write')),
    delete: async <T>() => Promise.reject<T>(new Error('unexpected write')),
  }
  const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async callback => callback(client)
  return { resource: usePipelineEditorResource(apiCall, () => id), requests, changeId: (next: string) => { id = next } }
}
afterEach(() => vi.useRealTimers())
describe('流水线编辑器首次读取保护', () => {
  it('归一 UUID 响应并回收成功期限', async () => {
    vi.useFakeTimers()
    const { resource, requests } = harness()
    const promise = resource.load()
    requests[0]!.resolve(detail(firstId.replaceAll('-', '').toUpperCase()))
    expect(await promise).not.toBeNull()
    expect(resource.error.value).toBeNull()
    expect(resource.pending.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })
  it.each([[403, 'forbidden'], [404, 'notFound'], [503, 'failed']])('HTTP %s 仍保持原错误动作分类', async (status, expected) => {
    const { resource, requests } = harness()
    const promise = resource.load()
    requests[0]!.reject({ response: { status } }); await promise
    expect(resource.error.value).toBe(expected)
    expect(resource.pipeline.value).toBeNull()
  })
  it('重复点击不重复发送，失败后重试清除错误', async () => {
    const { resource, requests } = harness()
    const first = resource.load(); await resource.load()
    expect(requests).toHaveLength(1)
    requests[0]!.reject(new Error('offline')); await first
    const retry = resource.load()
    expect(resource.error.value).toBeNull()
    requests[1]!.resolve(detail()); await retry
    expect(resource.pipeline.value?.pipeline_id).toBe(firstId)
  })
  it('15 秒真实传输期限中止并提供失败重试状态', async () => {
    vi.useFakeTimers()
    const { resource, requests } = harness()
    const promise = resource.load()
    expect(requests[0]!.config?.timeout).toBe(15_000)
    await vi.advanceTimersByTimeAsync(15_000); await promise
    expect((requests[0]!.config?.signal as AbortSignal).aborted).toBe(true)
    expect(resource.error.value).toBe('failed')
    expect(resource.pending.value).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })
  it('卸载中止传输且不产生错误', async () => {
    vi.useFakeTimers()
    const { resource } = harness()
    const promise = resource.load(); resource.clear(); await promise
    expect(resource.error.value).toBeNull()
    expect(resource.pipeline.value).toBeNull()
    expect(vi.getTimerCount()).toBe(0)
  })
  it('换资源后旧请求失效且新响应必须匹配当前资源', async () => {
    const { resource, requests, changeId } = harness()
    const first = resource.load(); changeId(secondId)
    const second = resource.load()
    requests[1]!.resolve(detail(firstId))
    await Promise.all([first, second])
    expect(resource.pipeline.value).toBeNull()
    expect(resource.error.value).toBe('failed')
    const retry = resource.load(); requests[2]!.resolve(detail(secondId)); await retry
    expect(resource.pipeline.value?.pipeline_id).toBe(secondId)
  })
})
