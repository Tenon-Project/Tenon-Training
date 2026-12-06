import { effectScope } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useRuntimeReleaseDetail } from '../../frontend/composables/useRuntimeReleaseDetail'
import type { RuntimeRelease } from '../../frontend/composables/runtimeReleaseParsers'

const first: RuntimeRelease = {
  id: '1f9422a9-713d-4e30-9fad-4132965c32be', name: 'first', version: 1,
  architectures_json: ['x86_64'], rollout_state: 'active', vulnerability_state: 'clean',
  verified_at: '2026-10-14T00:00:00Z', rollback_target_id: null,
}
const second: RuntimeRelease = { ...first, id: 'abf6e16f-d712-4f8d-a566-9339b970ee2a', name: 'second' }

function setup(fetch: (id: string) => Promise<unknown>) {
  const scope = effectScope()
  const detail = scope.run(() => useRuntimeReleaseDetail({
    fetch,
    fallback: id => [first, second].find(item => item.id === id) || null,
    history: release => [release],
    invalidMessage: () => 'Invalid detail',
    errorMessage: () => 'Unavailable',
  }))!
  return { scope, detail }
}

describe('Runtime release detail isolation', () => {
  it('ignores a late response after switching templates', async () => {
    let finishFirst: ((value: unknown) => void) | undefined
    const { detail, scope } = setup(id => id === first.id
      ? new Promise(resolve => { finishFirst = resolve })
      : Promise.resolve({ release: second, history: [second] }))
    const pending = detail.load(first.id)
    await detail.load(second.id)
    expect(detail.release.value?.id).toBe(second.id)
    finishFirst?.({ release: first, history: [first] })
    await pending
    expect(detail.release.value?.id).toBe(second.id)
    expect(detail.history.value).toEqual([second])
    scope.stop()
  })

  it('rejects another resource or another template history and keeps only known current data', async () => {
    for (const response of [{ release: second, history: [second] }, { release: first, history: [second] }]) {
      const { detail, scope } = setup(async () => response)
      await detail.load(first.id)
      expect(detail.error.value).toBe('Unavailable')
      expect(detail.release.value).toEqual(first)
      expect(detail.history.value).toEqual([first])
      scope.stop()
    }
  })

  it('recovers from failure and drops pending results on disposal', async () => {
    const fetch = vi.fn<(id: string) => Promise<unknown>>()
      .mockRejectedValueOnce(new Error('Network'))
      .mockResolvedValueOnce({ release: first, history: [first] })
    const { detail, scope } = setup(fetch)
    await detail.load(first.id)
    expect(detail.error.value).toBe('Unavailable')
    await detail.load(first.id)
    expect(detail.error.value).toBe('')
    expect(detail.loading.value).toBe(false)
    let finish: ((value: unknown) => void) | undefined
    fetch.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const pending = detail.load(second.id)
    scope.stop()
    finish?.({ release: second, history: [second] })
    await pending
    expect(detail.release.value).toBeNull()
    expect(detail.history.value).toEqual([])
  })
})
