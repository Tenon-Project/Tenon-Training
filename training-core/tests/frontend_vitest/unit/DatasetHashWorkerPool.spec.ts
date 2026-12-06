import { describe, expect, it, vi } from 'vitest'
import { DatasetHashWorkerPool } from '../../../frontend/composables/datasetHashWorkerPool'

function harness() {
  const workers: Array<{ onmessage: ((event: MessageEvent) => void) | null; onerror: (() => void) | null; postMessage: ReturnType<typeof vi.fn>; terminate: ReturnType<typeof vi.fn> }> = []
  const pool = new DatasetHashWorkerPool(() => 'blob:hash-worker', 2, () => {
    const worker = { onmessage: null, onerror: null, postMessage: vi.fn(), terminate: vi.fn() }
    workers.push(worker)
    return worker as unknown as Worker
  })
  return { pool, workers }
}

describe('dataset hash Worker pool', () => {
  it('reuses the same two Workers across files and releases them at the end', async () => {
    const { pool, workers } = harness()
    const file = new File(['abc'], 'image.png')
    const first = pool.hash(file, 4096, [], vi.fn()), second = pool.hash(file, 4096, [], vi.fn())
    expect(workers).toHaveLength(2)
    workers[0].onmessage!({ data: { type: 'done', hash: 'a'.repeat(64) } } as MessageEvent)
    await expect(first).resolves.toBe('a'.repeat(64))
    const third = pool.hash(file, 4096, [], vi.fn())
    expect(workers).toHaveLength(2)
    workers[0].onmessage!({ data: { type: 'done', hash: 'b'.repeat(64) } } as MessageEvent)
    workers[1].onmessage!({ data: { type: 'done', hash: 'c'.repeat(64) } } as MessageEvent)
    await Promise.all([second, third])
    pool.dispose()
    expect(workers.every(worker => worker.terminate.mock.calls.length === 1)).toBe(true)
  })

  it('terminates active work on disposal and rejects instead of hanging', async () => {
    const { pool, workers } = harness()
    const pending = pool.hash(new File(['abc'], 'a'), 4096, [], vi.fn())
    const rejected = expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    pool.dispose(); await rejected
    expect(workers[0].terminate).toHaveBeenCalledTimes(1)
    await expect(pool.hash(new File([], 'b'), 4096, [], vi.fn())).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('discards malformed hash results and allows a fresh Worker for retry', async () => {
    const { pool, workers } = harness()
    const pending = pool.hash(new File([], 'a'), 4096, [], vi.fn())
    workers[0].onmessage!({ data: { type: 'done', hash: '[object Object]' } } as MessageEvent)
    await expect(pending).rejects.toThrow('Worker hash failed')
    expect(workers[0].terminate).toHaveBeenCalledTimes(1)
    const retry = pool.hash(new File([], 'a'), 4096, [], vi.fn())
    expect(workers).toHaveLength(2)
    workers[1].onmessage!({ data: { type: 'done', hash: 'd'.repeat(64) } } as MessageEvent)
    await retry; pool.dispose()
  })
})
