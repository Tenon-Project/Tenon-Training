import { defineComponent, h } from 'vue'
import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useCvatPolling } from '../../../frontend/composables/useCvatPolling.ts'

afterEach(() => {
  vi.useRealTimers()
})

describe('useCvatPolling', () => {
  it('backs off, cancels, and never overlaps refreshes', async () => {
    vi.useFakeTimers()
    const refresh = vi.fn(async () => undefined)
    let polling: ReturnType<typeof useCvatPolling> | null = null
    const wrapper = mount(defineComponent({
      setup() {
        polling = useCvatPolling(refresh, { baseDelayMs: 1_000, maxDelayMs: 4_000 })
        return () => h('div')
      },
    }))

    polling!.schedule(true)
    await vi.advanceTimersByTimeAsync(999)
    expect(refresh).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(refresh).toHaveBeenCalledTimes(1)

    polling!.schedule(true)
    await vi.advanceTimersByTimeAsync(1_999)
    expect(refresh).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(refresh).toHaveBeenCalledTimes(2)

    polling!.schedule(true)
    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(refresh).toHaveBeenCalledTimes(2)
  })
})
