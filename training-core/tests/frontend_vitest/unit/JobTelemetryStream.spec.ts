import { defineComponent, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mockState = vi.hoisted(() => ({
  listeners: [] as Array<(event: { stream_id: string; event_type: string; data: unknown }) => void>,
  onStatus: null as ((status: string) => void) | null,
  fetchTicket: null as (() => Promise<{ url: string; expires_at: number }>) | null,
  connect: vi.fn(),
  close: vi.fn(),
}))

vi.mock('@tenon/plugin-sdk', () => ({
  PluginStreamClient: class {
    constructor(
      _pluginId: string,
      _streamId: string,
      opts: { fetchTicket: () => Promise<{ url: string; expires_at: number }>; onStatus?: (s: string) => void },
    ) {
      mockState.fetchTicket = opts.fetchTicket
      mockState.onStatus = opts.onStatus || null
    }
    onEvent(cb: (event: { stream_id: string; event_type: string; data: unknown }) => void) {
      mockState.listeners.push(cb)
    }
    async connect() {
      mockState.connect()
      if (mockState.fetchTicket) await mockState.fetchTicket()
      mockState.onStatus?.('open')
    }
    close() {
      mockState.close()
    }
  },
}))

import { useJobTelemetryStream } from '@plugin/composables/useJobTelemetryStream.ts'

describe('useJobTelemetryStream', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    mockState.listeners = []
    mockState.onStatus = null
    mockState.fetchTicket = null
    mockState.connect.mockReset()
    mockState.close.mockReset()
  })

  afterEach(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    vi.useRealTimers()
  })

  it('normalizes 32-char UUIDs, filters kinds, throttles bursts, catches up on reconnect & visibility, and closes when inactive', async () => {
    const rawHex = '11111111111141118111111111111111'
    const hyphenated = '11111111-1111-4111-8111-111111111111'
    const jobId = ref(rawHex)
    const active = ref(true)
    const onUpdate = vi.fn()
    const post = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        stream_id: `jobs/${hyphenated}/telemetry`,
        url: `/api/plugins/training-core/streams/jobs/${hyphenated}/telemetry/sse?ws_ticket=abc`,
        expires_at: Math.floor(Date.now() / 1000) + 300,
      },
    })

    const Harness = defineComponent({
      setup() {
        const stream = useJobTelemetryStream(jobId, active, ['resource'], onUpdate)
        return { status: stream.status }
      },
      template: '<div :data-status="status" />',
    })

    const wrapper = mount(Harness, {
      global: {
        provide: {
          httpClient: { get: vi.fn(), post },
          pluginSDK: { pluginId: 'training-core' },
        },
      },
    })

    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0]?.[0]).toContain(`/jobs/${hyphenated}/telemetry-stream-ticket`)
    expect(wrapper.attributes('data-status')).toBe('open')
    expect(onUpdate).toHaveBeenCalledExactlyOnceWith('resource') // initial read/subscribe gap

    const emit = (data: Record<string, unknown>) =>
      mockState.listeners.forEach(fn =>
        fn({
          stream_id: `plugin/training-core/jobs/${hyphenated}/telemetry`,
          event_type: 'training.telemetry.updated',
          data,
        }),
      )

    // Ignore wrong kind and wrong job_id
    emit({ job_id: hyphenated, kind: 'run_metric' })
    emit({ job_id: '22222222-2222-4222-8222-222222222222', kind: 'resource' })
    expect(onUpdate).toHaveBeenCalledTimes(1)

    // Initial catch-up has already refreshed; rapid burst within 1s coalesces
    emit({ job_id: hyphenated, kind: 'resource' })
    emit({ job_id: rawHex, kind: 'resource' })
    emit({ job_id: hyphenated, kind: 'resource' })
    expect(onUpdate).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(1000)
    expect(onUpdate).toHaveBeenCalledTimes(2)

    // Reconnect transition triggers immediate catchup
    mockState.onStatus?.('reconnecting')
    mockState.onStatus?.('open')
    expect(onUpdate).toHaveBeenCalledTimes(3)

    // Background tab closes SSE; returning to foreground reconnects and triggers catchup
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(wrapper.attributes('data-status')).toBe('closed')

    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(wrapper.attributes('data-status')).toBe('open')
    expect(onUpdate).toHaveBeenCalledTimes(4)

    // Turning inactive closes the SSE stream
    active.value = false
    await flushPromises()
    expect(mockState.close).toHaveBeenCalled()
    expect(wrapper.attributes('data-status')).toBe('closed')
    wrapper.unmount()
  })
})
