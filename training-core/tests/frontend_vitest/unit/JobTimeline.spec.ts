import { describe, expect, it } from 'vitest'
import { useJobTimeline } from '../../../frontend/composables/useJobTimeline.ts'

interface Timeline {
  timeline: { label: string }[]
  diagnostics: { code: string }[]
}

describe('job timeline read state', () => {
  it('keeps failure unknown until a successful response and retains known data on refresh failure', async () => {
    const state = useJobTimeline<Timeline>()
    await state.load(async () => null)
    expect(state.data.value).toBeNull()
    expect(state.loadError.value).toBe(true)
    await state.load(async () => ({ timeline: [], diagnostics: [] }))
    expect(state.loadError.value).toBe(false)
    const known = { timeline: [{ label: 'Running' }], diagnostics: [{ code: 'cleanup_failed' }] }
    await state.load(async () => known)
    await state.load(async () => { throw new Error('unavailable') })
    expect(state.data.value).toEqual(known)
    expect(state.loadError.value).toBe(true)
  })

  it('rejects missing or malformed lists instead of treating them as empty', async () => {
    const state = useJobTimeline<Timeline>()
    for (const response of [{}, { timeline: [] }, { timeline: [], diagnostics: null }, { timeline: {}, diagnostics: [] }]) {
      await state.load(async () => response as Timeline)
      expect(state.data.value).toBeNull()
      expect(state.loadError.value).toBe(true)
    }
  })

  it('ignores older, aborted and reset requests', async () => {
    const state = useJobTimeline<Timeline>()
    let finish: (value: Timeline) => void = () => undefined
    const stale = { timeline: [{ label: 'Stale' }], diagnostics: [] }
    const old = state.load(() => new Promise(resolve => { finish = resolve }))
    await state.load(async () => ({ timeline: [], diagnostics: [] }))
    finish(stale)
    await old
    expect(state.data.value?.timeline).toEqual([])

    const controller = new AbortController()
    const aborted = state.load(() => new Promise(resolve => { finish = resolve }), controller.signal)
    controller.abort()
    finish(stale)
    await aborted
    expect(state.data.value?.timeline).toEqual([])
    expect(state.loadError.value).toBe(false)

    const reset = state.load(() => new Promise(resolve => { finish = resolve }))
    state.reset()
    finish(stale)
    await reset
    expect(state.data.value).toBeNull()
    expect(state.loading.value).toBe(false)
  })
})
