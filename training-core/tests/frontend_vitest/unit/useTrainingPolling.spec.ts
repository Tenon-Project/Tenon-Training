import { defineComponent, h } from 'vue'
import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useTrainingPolling } from '../../../frontend/composables/useTrainingPolling.ts'

afterEach(() => {
  vi.useRealTimers()
})

describe('useTrainingPolling', () => {
  it('starts a new resource generation while an old request hangs and keeps the new timer alive', async () => {
    vi.useFakeTimers()
    let finishOld: () => void = () => undefined
    let polling: ReturnType<typeof useTrainingPolling> | null = null
    const refresh = vi.fn().mockImplementationOnce(() => new Promise<void>(resolve => { finishOld = resolve }))
      .mockImplementation(async () => { polling!.schedule(true) })
    const onInactive = vi.fn()
    const wrapper = mount(defineComponent({
      setup() {
        polling = useTrainingPolling(refresh, { baseDelayMs: 1_000, onInactive })
        return () => h('div')
      },
    }))
    polling!.schedule(true)
    polling!.refreshNow()
    expect(refresh).toHaveBeenCalledTimes(1)
    polling!.restart()
    await vi.advanceTimersByTimeAsync(0)
    expect(refresh).toHaveBeenCalledTimes(2)
    expect(onInactive).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(refresh).toHaveBeenCalledTimes(3)
    finishOld()
    await vi.advanceTimersByTimeAsync(2_000)
    expect(refresh).toHaveBeenCalledTimes(4)
    wrapper.unmount()
  })

  it('does not let an old completion unlock or interrupt a pending new resource read', async () => {
    vi.useFakeTimers()
    let finishOld: () => void = () => undefined
    let finishNew: () => void = () => undefined
    let polling: ReturnType<typeof useTrainingPolling> | null = null
    const refresh = vi.fn().mockImplementationOnce(() => new Promise<void>(resolve => { finishOld = resolve }))
      .mockImplementationOnce(async () => {
        await new Promise<void>(resolve => { finishNew = resolve })
        polling!.schedule(true)
      }).mockResolvedValue(undefined)
    const wrapper = mount(defineComponent({
      setup() {
        polling = useTrainingPolling(refresh, { baseDelayMs: 1_000 })
        return () => h('div')
      },
    }))
    polling!.schedule(true)
    polling!.refreshNow()
    polling!.restart()
    finishOld()
    await vi.advanceTimersByTimeAsync(20_000)
    document.dispatchEvent(new Event('visibilitychange'))
    expect(refresh).toHaveBeenCalledTimes(2)
    finishNew()
    await vi.advanceTimersByTimeAsync(1_000)
    expect(refresh).toHaveBeenCalledTimes(3)
    wrapper.unmount()
    polling!.restart()
    expect(refresh).toHaveBeenCalledTimes(3)
  })

  it('指数退避、卸载取消，并通知调用方中止未完成请求', async () => {
    vi.useFakeTimers()
    const refresh = vi.fn(async () => undefined)
    const onInactive = vi.fn()
    let polling: ReturnType<typeof useTrainingPolling> | null = null
    const wrapper = mount(defineComponent({
      setup() {
        polling = useTrainingPolling(refresh, {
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
})
