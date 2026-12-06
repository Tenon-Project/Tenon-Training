import { flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { groupUploadFiles, runDatasetUploadPipeline } from '../../../frontend/composables/datasetUploadPipeline'

describe('dataset upload pipeline', () => {
  it('按文件数和总分块数限制凭证批次', () => {
    const files = Array.from({ length: 33 }, () => ({ file: { size: 1 } }))
    expect(groupUploadFiles(files, 8).map(group => group.length)).toEqual([16, 16, 1])
    const large = [{ file: { size: 128 * 8 } }, ...files]
    expect(groupUploadFiles(large, 8).map(group => group.length)).toEqual([1, 16, 16, 1])
    expect(groupUploadFiles([], 8)).toEqual([])
    expect(() => groupUploadFiles([{ file: { size: 129 * 8 } }], 8)).toThrow()
    expect(() => groupUploadFiles(files, 0)).toThrow()
  })
  it('uploads the first ready file before the remaining credentials are prepared', async () => {
    let release!: () => void
    const upload = vi.fn<(item: number, signal: AbortSignal) => Promise<void>>().mockResolvedValue(undefined)
    const pending = runDatasetUploadPipeline([1, 2], {
      prepareConcurrency: 2, uploadConcurrency: 2,
      prepare: async item => { if (item === 2) await new Promise<void>(resolve => { release = resolve }); return [item] }, upload,
    })
    await flushPromises()
    expect(upload).toHaveBeenCalledWith(1, expect.any(AbortSignal))
    expect(upload).not.toHaveBeenCalledWith(2, expect.anything())
    release(); await pending
    expect(upload.mock.calls.map(call => call[0])).toEqual([1, 2])
  })

  it('bounds uploads across files and transfers each chunk exactly once', async () => {
    let active = 0, peak = 0
    const transferred: string[] = [], releases: Array<() => void> = []
    const pending = runDatasetUploadPipeline([1, 2, 3, 4], {
      prepareConcurrency: 4, uploadConcurrency: 3,
      prepare: async item => [`${item}:0`, `${item}:1`],
      upload: async chunk => {
        peak = Math.max(peak, ++active)
        await new Promise<void>(resolve => { releases.push(resolve) })
        transferred.push(chunk); active--
      },
    })
    for (let step = 0; step < 10; step++) {
      await flushPromises()
      while (releases.length) releases.shift()!()
    }
    await pending
    expect(peak).toBe(3)
    expect(transferred).toHaveLength(8)
    expect(new Set(transferred).size).toBe(8)
  })

  it('aborts pending preparation and drains transfers before reporting a failure', async () => {
    const failure = new Error('storage unavailable')
    let cancelled = false
    const prepared: number[] = []
    const pending = runDatasetUploadPipeline([1, 2, 3], {
      prepareConcurrency: 2, uploadConcurrency: 2,
      prepare: async (item, signal) => {
        prepared.push(item)
        if (item === 2) await new Promise<void>((_yes, no) => signal.addEventListener('abort', () => { cancelled = true; no(new Error('aborted')) }, { once: true }))
        return [item]
      },
      upload: async () => { throw failure },
    })
    await expect(pending).rejects.toBe(failure)
    expect(cancelled).toBe(true)
    expect(prepared).toEqual([1, 2])
  })

  it('does not start requests after an external cancellation', async () => {
    const controller = new AbortController(); controller.abort()
    const prepare = vi.fn(async () => [])
    await expect(runDatasetUploadPipeline([1], { prepareConcurrency: 2, uploadConcurrency: 2, signal: controller.signal, prepare, upload: vi.fn() })).rejects.toMatchObject({ name: 'AbortError' })
    expect(prepare).not.toHaveBeenCalled()
  })
})
