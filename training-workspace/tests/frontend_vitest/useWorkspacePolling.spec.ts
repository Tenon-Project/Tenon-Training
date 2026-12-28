import { defineComponent, h } from 'vue'
import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useWorkspacePolling } from '../../frontend/composables/useWorkspacePolling.ts'

afterEach(() => {
  vi.useRealTimers()
})

describe('useWorkspacePolling', () => {
  it('backs off, cancels on unmount, and notifies the caller to abort active work', async () => {
    vi.useFakeTimers()
    const refresh = vi.fn(async () => undefined)
    const onInactive = vi.fn()
    let polling: ReturnType<typeof useWorkspacePolling> | null = null
    const wrapper = mount(defineComponent({
      setup() {
        polling = useWorkspacePolling(refresh, {
          baseDelayMs: 1_000,
          maxDelayMs: 4_000,
          onInactive,
        })
        return () => h('div')
      },
    }))

    polling!.schedule(true)
    await vi.advanceTimersByTimeAsync(1_000)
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
    expect(onInactive).toHaveBeenCalledTimes(1)
  })
  it('applies a dynamic cap only to the caller and respects a Retry-After minimum', async () => {
    vi.useFakeTimers()
    const refresh = vi.fn(async () => undefined)
    let cap = 3000
    let polling: ReturnType<typeof useWorkspacePolling>
    const wrapper = mount(defineComponent({ setup() {
      polling = useWorkspacePolling(refresh, { maxDelayMs: () => cap })
      return () => h('div')
    } }))
    polling!.schedule(true); await vi.advanceTimersByTimeAsync(1000)
    polling!.schedule(true); await vi.advanceTimersByTimeAsync(2000)
    polling!.schedule(true); await vi.advanceTimersByTimeAsync(3000)
    expect(refresh).toHaveBeenCalledTimes(3)
    cap = 15000
    polling!.schedule(true, 12000)
    await vi.advanceTimersByTimeAsync(11999)
    expect(refresh).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(1)
    expect(refresh).toHaveBeenCalledTimes(4)
    wrapper.unmount()
  })
})
