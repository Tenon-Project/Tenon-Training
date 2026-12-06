import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import UnifiedTimelinePanel from '../../../frontend/UnifiedTimelinePanel.vue'

const pass = { template: '<div><slot /><slot name="opposite" /></div>' }
async function render(get: ReturnType<typeof vi.fn>, compact = true) {
  const wrapper = mount(UnifiedTimelinePanel, {
    props: { projectId: 'project-1', jobId: 'job-1', compact },
    global: {
      provide: { httpClient: { get }, pluginFrontendHost: { hasPermission: () => true } },
      stubs: {
        VCard: pass, VCardTitle: pass, VCardText: { template: '<section class="body"><slot /></section>' },
        VRow: pass, VCol: pass, VChip: pass, VTimeline: pass, VTimelineItem: pass,
        VIcon: true, VSpacer: true, VSelect: true,
        VAlert: { template: '<aside role="alert"><slot /></aside>' },
        VBtn: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' },
      },
    },
  })
  await flushPromises()
  return wrapper
}
const response = (events: unknown[] = []) => ({ status: 1, data: { events, next_cursor: null, total: events.length } })

describe('compact runtime events', () => {
  it('clears a pagination error after successfully retrying the same page', async () => {
    const event = { id: 'first', label: 'First event', status: 'info', source: 'sdk' }
    const get = vi.fn().mockResolvedValueOnce({ status: 1, data: { events: [event], next_cursor: 'next', total: 2 } })
      .mockRejectedValueOnce(new Error('unavailable'))
      .mockResolvedValue(response([{ ...event, id: 'second', label: 'Second event' }]))
    const wrapper = await render(get)
    await wrapper.findAll('button').at(-1)!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    await wrapper.findAll('button').at(-1)!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('First event')
    expect(wrapper.text()).toContain('Second event')
    wrapper.unmount()
  })

  it('keeps refresh and pagination usable while a previous task request remains pending', async () => {
    let finishOld: (value: unknown) => void = () => undefined
    let finishRefresh: (value: unknown) => void = () => undefined
    const event = { id: 'current', label: 'Current event', status: 'info', source: 'sdk' }
    const get = vi.fn().mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
      .mockResolvedValueOnce({ status: 1, data: { events: [event], next_cursor: 'next', total: 2 } })
      .mockResolvedValueOnce(response([{ ...event, id: 'next', label: 'Next event' }]))
      .mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve }))
    const wrapper = await render(get)
    const oldSignal = get.mock.calls[0]?.[1]?.signal as AbortSignal
    await wrapper.setProps({ jobId: 'job-2' })
    await flushPromises()
    expect(oldSignal.aborted).toBe(true)
    expect(wrapper.get('button').attributes('disabled')).toBeUndefined()
    await wrapper.findAll('button').at(-1)!.trigger('click')
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(3)
    expect(wrapper.text()).toContain('Next event')
    await wrapper.get('button').trigger('click')
    finishOld(response())
    await flushPromises()
    expect(wrapper.get('button').attributes('disabled')).toBeDefined()
    finishRefresh(response())
    await flushPromises()
    expect(wrapper.get('button').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('releases old pagination when switching tasks without waiting for the old response', async () => {
    let finish: (value: unknown) => void = () => undefined
    const event = { id: 'first', label: 'First event', status: 'info', source: 'sdk' }
    const get = vi.fn().mockResolvedValueOnce({ status: 1, data: { events: [event], next_cursor: 'next', total: 2 } })
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce({ status: 1, data: { events: [{ ...event, id: 'current-base', label: 'Current base' }], next_cursor: 'current-next', total: 2 } })
      .mockResolvedValue(response([{ ...event, id: 'current', label: 'Current event' }]))
    const wrapper = await render(get)
    await wrapper.findAll('button').at(-1)!.trigger('click')
    await wrapper.setProps({ jobId: 'job-2' })
    await flushPromises()
    await wrapper.findAll('button').at(-1)!.trigger('click')
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(4)
    expect(get.mock.calls[3]?.[0]).toContain('cursor=current-next')
    finish(response([{ ...event, label: 'Old pagination' }]))
    await flushPromises()
    expect(wrapper.text()).toContain('Current event')
    expect(wrapper.text()).not.toContain('Old pagination')
    wrapper.unmount()
  })

  it('keeps a successful empty result inline with refresh instead of a large empty panel', async () => {
    const get = vi.fn().mockResolvedValue(response())
    const wrapper = await render(get)
    expect(wrapper.find('.body').exists()).toBe(false)
    expect(wrapper.text()).toContain('unifiedTimeline.noEvents')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('keeps the regular empty layout outside compact mode', async () => {
    const wrapper = await render(vi.fn().mockResolvedValue(response()), false)
    expect(wrapper.find('.unified-timeline-panel__empty').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows a retryable read failure, not an empty success', async () => {
    const wrapper = await render(vi.fn().mockRejectedValueOnce(new Error('unavailable')).mockResolvedValue(response()))
    expect(wrapper.get('[role="alert"]').text()).toContain('unifiedTimeline.loadFailed')
    expect(wrapper.text()).not.toContain('unifiedTimeline.noEvents')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('unifiedTimeline.noEvents')
    wrapper.unmount()
  })

  it('discards late events after switching tasks', async () => {
    let finish: (value: unknown) => void = () => undefined
    const get = vi.fn().mockImplementationOnce(() => new Promise(resolve => { finish = resolve })).mockResolvedValue(response())
    const wrapper = await render(get)
    expect(wrapper.text()).not.toContain('unifiedTimeline.noEvents')
    await wrapper.setProps({ jobId: 'job-2' })
    await flushPromises()
    finish(response([{ id: 'old', label: 'Private old event', status: 'info', source: 'sdk' }]))
    await flushPromises()
    expect(wrapper.text()).not.toContain('Private old event')
    expect(wrapper.text()).toContain('unifiedTimeline.noEvents')
    wrapper.unmount()
  })
})
