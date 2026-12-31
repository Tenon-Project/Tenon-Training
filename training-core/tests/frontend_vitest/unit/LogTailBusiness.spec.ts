import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import { ref } from 'vue'
import * as components from 'vuetify/components'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import LogTail from '@plugin/components/LogTail.vue'
import { parseBusinessLogPage } from '@plugin/composables/trainingLogViewerSource.ts'
import zh from '@/i18n/locales/zh-CN'

const id = 'f0050000-0000-4000-8000-000000000001'
const execution = 'dispatch-' + '6a99cce97549de6eeea1a54c8a2db7a85bc1c3b597fc2e630384e7799a2456b1'
class Source extends EventTarget {
  static instances: Source[] = []
  constructor() { super(); Source.instances.push(this) }
  close(): void {}
  message(text: string, seq: number, fields: Record<string, unknown> = {}) {
    this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ stream_id: `plugin/training-core/jobs/${id}/all`, seq, event_type: 'training.log.chunk', data: { text, offset: seq, seq, job_id: id, stream: 'stdout', exec_handle_id: execution, ...fields } }) }))
  }
}
const envelope = (data: unknown) => ({ status: 1, data })
const hit = { execution_id: execution, stream: 'stderr', seq_start: '41', seq_end: '42', line_start: '8000', segment_start: '8000', refresh_index: 0, text: 'CUDA OOM', match_start: '8005', match_end: '8008', display_ranges: [[5,8]], styles: [{ start: 5, end: 8, fg:'#cc0000' }] }
const page = (items: unknown[]) => envelope({ items, backend_epoch: '1', as_of: '2026-12-31T00:00:00Z', next_cursor: null, coverage: 'complete', history_status: 'full' })
const wrappers: Array<ReturnType<typeof mount>> = []
const geometryKeys = ['clientHeight','clientWidth','scrollTo'] as const
const geometry = geometryKeys.map(key => Object.getOwnPropertyDescriptor(HTMLElement.prototype,key))
beforeEach(() => { vi.useFakeTimers(); vi.stubGlobal('visualViewport', undefined); vi.stubGlobal('EventSource', Source); Source.instances=[]; Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable:true, get:()=>360 }); Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable:true, get:()=>800 }); Object.defineProperty(HTMLElement.prototype, 'scrollTo', { configurable:true, value:()=>{} }) })
afterEach(() => { wrappers.splice(0).forEach(w => w.unmount()); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); geometryKeys.forEach((key,index)=>{ const old=geometry[index]; if(old) Object.defineProperty(HTMLElement.prototype,key,old); else Reflect.deleteProperty(HTMLElement.prototype,key) }) })
async function render(finished = false, gap = false) {
  const allowed = ref(true)
  const history = envelope({ job_id: id, stream: 'all', chunks: [{ text: 'progress long', seq: 0, offset: 0, stream: 'stdout', available: true, exec_handle_id: execution }], log_viewer_contract: 1, ...(gap ? {log_viewer_gap:true, history_status:'incomplete'} : {}), log_viewer_executions: [{ id: execution }], coverage: 'complete', history_status: 'full' })
  const get = vi.fn((url: string) => Promise.resolve(url.includes('/logs/context') || url.includes('keyword=') ? page([hit]) : history))
  const post = vi.fn().mockResolvedValue(envelope({ stream_id: `jobs/${id}/all`, url: '/streams/fixture/sse', expires_at: Math.floor(Date.now()/1000)+60 }))
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/jobs/:id', component: { template: '<div />' } }] })
  await router.push(`/jobs/${id}`)
  const wrapper = mount(LogTail, { attachTo: document.body, props: { jobId: id, finished }, global: { plugins: [router, createI18n({legacy:false,locale:'zh-CN',messages:{'zh-CN':zh}}),createVuetify({components})], provide: { httpClient: { get, post }, pluginFrontendHost: {hasPermission: ()=>allowed.value}, pluginSDK: { pluginId: 'training-core', i18n: (key: string) => key } } } })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, get, allowed }
}
describe('new training business log viewer', () => {
  it('renders a shorter CR refresh and retains split ANSI and CRLF terminal output', async () => {
    const { wrapper, allowed } = await render()
    const rows = () => wrapper.findAll('.tlv-line .tlv-text').map(r=>r.text())
    expect(rows()).toEqual(['progress long'])
    Source.instances[0]!.message('\rX', 1)
    await vi.advanceTimersByTimeAsync(120); await flushPromises()
    expect(rows()).toEqual(['X'])
    Source.instances[0]!.message('\r\n\x1b[3', 2)
    Source.instances[0]!.message('1mERROR\x1b[0m\n', 3)
    await vi.advanceTimersByTimeAsync(120); await flushPromises()
    expect(rows()).toEqual(['X', 'ERROR'])
    expect(wrapper.find('.tlv-text span[style*="color"]').exists()).toBe(true)
    allowed.value = false
    await flushPromises()
    expect(rows()).toEqual([])
    expect(wrapper.text()).not.toContain('ERROR')
  })
  it('only shows real selected execution and applies its search scope', async () => {
    const { wrapper, get } = await render(true)
    await wrapper.get('.training-business-log__executions').setValue(execution)
    await flushPromises()
    expect(wrapper.findAll('.tlv-line .tlv-text').map(row=>row.text())).toEqual(['progress long'])
    expect(get.mock.calls.some(([url])=>url.includes('/logs?') && url.includes('exec_handle_id='+execution))).toBe(true)
    const input=wrapper.get('input[type=search]')
    await input.setValue('OOM'); await input.trigger('keydown', { key:'Enter' }); await flushPromises()
    expect(get.mock.calls.some(([url])=>url.includes('keyword=OOM') && url.includes('exec_handle_id='+execution))).toBe(true)
    expect(wrapper.findAll('button').some(button=>button.text()==='下载')).toBe(false)
  })
  it('uses execution-local SSE sequence and separates a genuine authenticated stream gap', async () => {
    const { wrapper } = await render()
    await wrapper.get('.training-business-log__executions').setValue(execution)
    await flushPromises()
    const source = Source.instances.at(-1)!
    source.message('ignored', 100, { exec_handle_id: 'other' })
    source.message('\n\x1b[31mfirst', 101, { execution_seq: 1 })
    source.message('', 102, { execution_seq: 2, record_type: 'gap', gap_size: 64 })
    source.message('next\n', 103, { execution_seq: 3 })
    await vi.advanceTimersByTimeAsync(120); await flushPromises()
    const rows = wrapper.findAll('.tlv-line .tlv-text')
    expect(rows.map(row=>row.text())).toEqual(['progress long', 'first', '[未采集 64 字节日志]', 'next'])
    expect(rows[3]!.find('span[style*="color"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('部分训练日志未能采集')
  })
  it('uses the authorized real execution and byte offsets for historical context', async () => {
    const { wrapper, get } = await render(true)
    expect(Source.instances).toHaveLength(0)
    const input = wrapper.get('input[type=search]')
    await input.setValue('OOM')
    await input.trigger('keydown', { key:'Enter' })
    await flushPromises()
    const search = get.mock.calls.find(([url])=>url.includes('keyword='))
    expect(search?.[0]).toContain('keyword=OOM')
    await wrapper.findAll('button').find(button => button.text() === '1 / 1')!.trigger('click')
    await flushPromises()
    const context = get.mock.calls.find(([url])=>url.includes('/logs/context'))
    expect(context?.[0]).toContain(`exec_handle_id=${execution}`)
    expect(context?.[0]).toContain('byte_start=8005')
    expect(wrapper.get('.tlv-match').text()).toBe('OOM')
  })
  it('reports real terminal gap status without inventing missing lines', async () => {
    const { wrapper } = await render(true, true)
    expect(wrapper.text()).toContain('部分训练日志未能采集')
    expect(wrapper.findAll('.tlv-line .tlv-text').map(row=>row.text())).toEqual(['progress long'])
  })
  it('rejects guessed historic byte positions and preserves BIGINT offsets', () => {
    const raw = { ...hit, line_start: '9223372036854775800', segment_start: '9223372036854775800' }
    expect(parseBusinessLogPage(page([raw]).data).items[0]?.lineStart).toBe(raw.line_start)
    expect(()=>parseBusinessLogPage(page([{...hit, line_start: 12}]).data)).toThrow('Invalid log offset')
  })
})
