import { describe, expect, it, vi } from 'vitest'
import { usePipelineDraftValidation } from '../../frontend/composables/usePipelineDraftValidation.ts'
import type { TrainingHttpClient, TrainingRequestConfig, useTrainingApi } from '../../frontend/composables/useTrainingApi.ts'
import type { PipelineDraftPayload } from '../../frontend/types/pipeline.ts'

function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

const result = {
  pipeline_id: 'pipeline-a', is_valid: true, ready_to_run: false,
  errors: [], warnings: [{ code: 'step_incomplete', step_key: 'train', fields: ['gpu'] }],
  step_count: 1, edge_count: 0,
}

function harness() {
  let pipelineId = 'pipeline-a'
  let draft: PipelineDraftPayload = { name: 'Train', description: '', steps: [], edges: [] }
  const post = vi.fn<(config?: TrainingRequestConfig) => Promise<unknown>>()
  const client: TrainingHttpClient = {
    get: async <T>() => Promise.reject<T>(new Error('Unexpected GET')),
    post: async <T>(_url: string, _data?: unknown, config?: TrainingRequestConfig) => await post(config) as T,
    put: async <T>() => Promise.reject<T>(new Error('Unexpected PUT')),
    delete: async <T>() => Promise.reject<T>(new Error('Unexpected DELETE')),
  }
  const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async <T>(callback: (client: TrainingHttpClient) => Promise<T>) => callback(client)
  const validation = usePipelineDraftValidation(apiCall, () => ({ pipelineId, draft }))
  return { validation, post, setPipeline: (id: string) => { pipelineId = id }, editDraft: () => { draft = { ...draft, name: 'Changed' } } }
}

describe('pipeline draft validation request lifecycle', () => {
  it('aborts an unresponsive request within 15 seconds and allows retry', async () => {
    vi.useFakeTimers()
    try {
      const { validation, post } = harness()
      post.mockImplementation(config => new Promise((_, reject) => {
        const signal = config?.signal
        if (!(signal instanceof AbortSignal)) throw new Error('Abort signal missing')
        signal.addEventListener('abort', () => reject(new Error('Request aborted')), { once: true })
      }))
      const pending = validation.validate()
      expect(post.mock.calls[0]?.[0]?.timeout).toBe(15_000)
      await vi.advanceTimersByTimeAsync(14_999)
      expect(validation.loading.value).toBe(true)
      await vi.advanceTimersByTimeAsync(1)
      expect(await pending).toBeNull()
      expect(validation.loading.value).toBe(false)
      expect(validation.failed.value).toBe(true)
      expect(vi.getTimerCount()).toBe(0)
      post.mockResolvedValueOnce(result)
      expect(await validation.validate()).toEqual(result)
      expect(validation.failed.value).toBe(false)
      expect(vi.getTimerCount()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('aborts the transport when a draft is cleared without reporting a failure', async () => {
    const { validation, post } = harness()
    let requestSignal: AbortSignal | undefined
    post.mockImplementation(config => new Promise((_, reject) => {
      const signal = config?.signal
      if (!(signal instanceof AbortSignal)) throw new Error('Abort signal missing')
      requestSignal = signal
      signal.addEventListener('abort', () => reject(new Error('Request aborted')), { once: true })
    }))
    const pending = validation.validate()
    validation.clear()
    expect(requestSignal?.aborted).toBe(true)
    expect(await pending).toBeNull()
    expect(validation.failed.value).toBe(false)
    expect(validation.loading.value).toBe(false)
  })

  it('allows a real retry after failure and clears the failure on success', async () => {
    const { validation, post } = harness()
    post.mockRejectedValueOnce(new Error('Network unavailable')).mockResolvedValueOnce(result)
    expect(await validation.validate()).toBeNull()
    expect(validation.failed.value).toBe(true)
    expect(validation.loading.value).toBe(false)
    expect(await validation.validate()).toEqual(result)
    expect(validation.failed.value).toBe(false)
    expect(validation.warnings.value).toEqual(result.warnings)
  })

  it('prevents duplicate requests while one validation is in progress', async () => {
    const { validation, post } = harness()
    const pending = deferred()
    post.mockReturnValue(pending.promise)
    const first = validation.validate()
    expect(await validation.validate()).toBeNull()
    expect(post).toHaveBeenCalledTimes(1)
    pending.resolve(result)
    expect(await first).toEqual(result)
  })

  it.each(['project', 'draft'] as const)('ignores responses after a %s scope change', async change => {
    const { validation, post, setPipeline, editDraft } = harness()
    const pending = deferred()
    post.mockReturnValue(pending.promise)
    const first = validation.validate()
    if (change === 'project') setPipeline('pipeline-b')
    else editDraft()
    pending.resolve(result)
    expect(await first).toBeNull()
    expect(validation.errors.value).toEqual([])
    expect(validation.warnings.value).toEqual([])
    expect(validation.failed.value).toBe(false)
  })

  it('does not let an invalidated request release or overwrite a newer request', async () => {
    const { validation, post } = harness()
    const old = deferred()
    const current = deferred()
    post.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const first = validation.validate()
    validation.clear()
    const second = validation.validate()
    old.reject(new Error('Old failure'))
    expect(await first).toBeNull()
    expect(validation.loading.value).toBe(true)
    expect(validation.failed.value).toBe(false)
    current.resolve(result)
    expect(await second).toEqual(result)
    expect(validation.loading.value).toBe(false)
  })

  it.each([
    { ...result, pipeline_id: 'foreign-pipeline' },
    { ...result, unexpected: true },
    { ...result, is_valid: 'true' },
  ])('rejects wrong-resource and malformed responses', async response => {
    const { validation, post } = harness()
    post.mockResolvedValue(response)
    expect(await validation.validate()).toBeNull()
    expect(validation.failed.value).toBe(true)
    expect(validation.warnings.value).toEqual([])
  })

  it.each([
    { scope: 'pipeline-a', response: 'PIPELINE-A' },
    { scope: 'PIPELINE-A', response: 'pipeline-a' },
    { scope: 'pipeline-a', response: 'pipeline-a' },
  ])('accepts pipeline ids that differ only by hyphens or case ($scope vs $response)', async ({ scope, response }) => {
    const { validation, post, setPipeline } = harness()
    setPipeline(scope)
    post.mockResolvedValue({ ...result, pipeline_id: response })
    expect(await validation.validate()).toEqual({ ...result, pipeline_id: response })
    expect(validation.failed.value).toBe(false)
    expect(validation.warnings.value).toEqual(result.warnings)
  })
})
