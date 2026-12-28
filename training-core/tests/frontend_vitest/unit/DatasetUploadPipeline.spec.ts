import { flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { groupUploadFiles, runDatasetUploadPipeline, resolveDirectoryPacks } from '@plugin/composables/datasetUploadPipeline'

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
  it('uses the advertised batch limit without exceeding per-file or chunk caps', () => {
    const files = Array.from({ length: 12005 }, (_, index) => ({ file: { size: 512 }, index }))
    const legacy = groupUploadFiles(files, 8 * 1024 * 1024)
    const groups = groupUploadFiles(files, 8 * 1024 * 1024, 64)
    expect(legacy).toHaveLength(751)
    expect(groups).toHaveLength(188)
    expect(groups.flat().map(entry => entry.index)).toEqual(files.map(entry => entry.index))
    expect(Math.max(...groups.map(group => group.length))).toBe(64)
    const mixed = [{ file: { size: 1024 ** 3 } }, ...files]
    const mixedGroups = groupUploadFiles(mixed, 8 * 1024 * 1024, 64)
    expect(mixedGroups[0]).toHaveLength(1)
    for (const group of mixedGroups) {
      expect(group.reduce((sum, item) => sum + Math.max(1, Math.ceil(item.file.size / (8 * 1024 * 1024))), 0)).toBeLessThanOrEqual(128)
    }
    expect(groupUploadFiles(files, 8 * 1024 * 1024, 1000)).toHaveLength(legacy.length)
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

describe('packed directory upload', () => {
  it('preserves server order and limits 12005 small files to 24 transfers', () => {
    const entries = Array.from({ length: 12005 }, (_, i) => ({ path: `images/${i}.png`, file: { size: 512 } }))
    const packs = Array.from({ length: 24 }, (_, i) => {
      const parts = entries.slice(i * 512, (i + 1) * 512)
      return { id: i.toString(16).padStart(64, '0'), paths: parts.map(item => item.path), size_bytes: parts.length * 512, upload_required: true }
    })
    const result = resolveDirectoryPacks(packs, entries.slice().reverse())
    expect(result.groups).toHaveLength(24)
    expect(result.groups.flatMap(group => group.parts)).toEqual(entries)
    expect(result.packedPaths.size).toBe(12005)
  })
  it('rejects duplicate paths, missing entries, size mismatch, and false cache hints', () => {
    const entries = [{ path: 'a', file: { size: 1 } }, { path: 'big', file: { size: 1024 ** 2 } }]
    const pack = { id: 'a'.repeat(64), paths: ['a'], size_bytes: 1, upload_required: true }
    for (const bad of [{ ...pack, paths: ['a','a'], size_bytes: 2 }, { ...pack, paths: ['missing'] }, { ...pack, size_bytes: 2 }, { ...pack, upload_required: false }, { ...pack, paths: ['big'], size_bytes: 1024 ** 2 }]) {
      expect(() => resolveDirectoryPacks([bad], entries)).toThrow()
    }
    expect(resolveDirectoryPacks([pack], entries).packedPaths.has('big')).toBe(false)
  })
})
