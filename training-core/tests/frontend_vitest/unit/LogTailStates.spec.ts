import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import { ref, type Ref } from 'vue'
import * as components from 'vuetify/components'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import LogTail from '../../../frontend/components/LogTail.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

const id = 'f0050000-0000-4000-8000-000000000001'
const history = (text = '') => ({ status: 1, data: { job_id: id, stream: 'all', chunks: text ? [{ text, offset: 0, seq: 0, available: true, stream: 'stdout' }] : [] } })
class Source extends EventTarget {
  static instances: Source[] = []
  constructor() { super(); Source.instances.push(this) }
  close(): void {}
  message(text: string, offset: number, seq = offset, payloadSeq = seq): void {
    this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ stream_id: `plugin/training-core/jobs/${id}/all`, seq, event_type: 'training.log.chunk', data: { text, offset, seq: payloadSeq, job_id: id, stream: 'stdout' } }) }))
  }
}
const wrappers: Array<ReturnType<typeof mount>> = []
const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('visualViewport', undefined)
  vi.stubGlobal('EventSource', Source)
  Source.instances = []
})
afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount())
  if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
  else Reflect.deleteProperty(navigator, 'clipboard')
  vi.useRealTimers(); vi.unstubAllGlobals()
})
async function render(get = vi.fn().mockResolvedValue(history()), post = vi.fn().mockResolvedValue({ status: 1, data: { stream_id: `jobs/${id}/all`, url: '/streams/fixture/sse', expires_at: Math.floor(Date.now() / 1000) + 60 } }), allowed: Ref<boolean> = ref(true), finished = false) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/jobs/:id', component: { template: '<div />' } }] })
  await router.push(`/jobs/${id}`)
  const wrapper = mount(LogTail, {
    props: { jobId: id, finished },
    global: { plugins: [router, createVuetify({ components })], provide: {
      httpClient: { get, post }, pluginFrontendHost: { hasPermission: () => allowed.value }, pluginSDK: { pluginId: 'training-core', i18n: (key: string, params?: Record<string, string | number>) => {
        const value = key.split('.').reduce<unknown>((value, part) => value && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined, zhCN)
        return typeof value === 'string' ? value.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name) => params?.[name] === undefined ? match : String(params[name])) : key
      } },
    } },
  })
  wrappers.push(wrapper)
  return wrapper
}
describe('日志区域反馈与正文操作', () => {
  it('执行重试从零偏移开始时仍按持久化序号接收日志，并拒绝序号不一致的事件', async () => {
    const wrapper = await render(vi.fn().mockResolvedValue(history('first execution\n')))
    await flushPromises()
    Source.instances[0]!.message('second execution\n', 0, 1)
    Source.instances[0]!.message('invalid\n', 0, 2, 3)
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('first execution\nsecond execution')
  })
  it('完整日志不重复 Tab 标题，概览预览保留独立标题', async () => {
    const wrapper = await render(vi.fn().mockResolvedValue(history('actual\n')), undefined, undefined, true)
    await flushPromises()
    const toolbar = wrapper.get('.training-log-tail__toolbar')
    expect(toolbar.find('.mdi-console-line').exists()).toBe(false)
    expect(toolbar.findAll('span').some(span => span.text() === '日志')).toBe(false)
    expect(toolbar.text()).toContain('已结束')
    expect(toolbar.text()).toContain('导出日志')
    expect(toolbar.find('[aria-label="暂停"]').exists()).toBe(true)
    expect(toolbar.find('[aria-label="清空"]').exists()).toBe(true)
    await wrapper.setProps({ compact: true })
    expect(toolbar.text()).toContain('日志（最新 100 行）')
    expect(toolbar.find('.mdi-console-line').exists()).toBe(true)
    expect(toolbar.text()).toContain('打开完整日志')
  })

  it('视口变化保持自动滚尾，暂停时保留阅读位置，卸载释放观察器', async () => {
    class Observer implements ResizeObserver {
      static instances: Observer[] = []
      targets = new Set<Element>()
      constructor(readonly callback: ResizeObserverCallback) { Observer.instances.push(this) }
      observe(target: Element): void { this.targets.add(target) }
      unobserve(target: Element): void { this.targets.delete(target) }
      disconnect = vi.fn(() => { this.targets.clear() })
    }
    vi.stubGlobal('ResizeObserver', Observer)
    const wrapper = await render(vi.fn().mockResolvedValue(history('actual\n')))
    await flushPromises()
    const element = wrapper.get('pre').element
    Object.defineProperty(element, 'scrollHeight', { value: 1000, configurable: true })
    element.scrollTop = 10
    const observer = Observer.instances.find(item => item.targets.has(element))!
    observer.callback([], observer)
    expect(element.scrollTop).toBe(1000)
    await wrapper.get('[aria-label="暂停"]').trigger('click')
    element.scrollTop = 50
    observer.callback([], observer)
    expect(element.scrollTop).toBe(50)
    wrapper.unmount()
    expect(observer.disconnect).toHaveBeenCalled()
  })

  it('清空仅影响当前窗口，不把已存在的日志说成无记录', async () => {
    const wrapper = await render(vi.fn().mockResolvedValue(history('existing\n')))
    await flushPromises()
    await wrapper.get('[aria-label="清空"]').trigger('click')
    expect(wrapper.find('pre').exists()).toBe(false)
    expect(wrapper.text()).toContain('已清空当前窗口')
    expect(wrapper.text()).not.toContain('暂无日志记录')
    Source.instances[0]!.message('replay\n', 0)
    await flushPromises()
    expect(wrapper.find('pre').exists()).toBe(false)
    Source.instances[0]!.message('fresh\n', 20)
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('fresh')
    expect(wrapper.text()).not.toContain('已清空当前窗口')
  })

  it('全局读取权限撤销时丢弃暂停快照，恢复期间不闪回旧正文', async () => {
    const allowed = ref(true)
    let finish!: (value: ReturnType<typeof history>) => void
    const get = vi.fn().mockResolvedValueOnce(history('old private\n')).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const wrapper = await render(get, undefined, allowed)
    await flushPromises()
    await wrapper.get('[aria-label="暂停"]').trigger('click')
    allowed.value = false
    await flushPromises()
    expect(wrapper.find('pre').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('old private')
    allowed.value = true
    await flushPromises()
    expect(wrapper.find('pre').exists()).toBe(false)
    finish(history('fresh output\n'))
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('fresh output')
    expect(wrapper.find('[aria-label="暂停"]').exists()).toBe(true)
  })

  it('加载完成前不显示空态，结束任务无日志与运行等待区分', async () => {
    let resolve!: (value: ReturnType<typeof history>) => void
    const pending = new Promise<ReturnType<typeof history>>(done => { resolve = done })
    const wrapper = await render(vi.fn().mockImplementation(() => pending), undefined, undefined, true)
    expect(wrapper.find('[role="progressbar"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无日志记录')
    resolve(history())
    await flushPromises()
    expect(Source.instances).toHaveLength(0)
    expect(wrapper.text()).toContain('暂无日志记录')
    expect(wrapper.text()).toContain('已结束')
    expect(wrapper.text()).not.toContain('等待日志输出')
    expect(wrapper.text()).not.toContain('实时')
    await wrapper.setProps({ finished: false })
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    await flushPromises()
    expect(wrapper.text()).toContain('等待日志输出')
  })
  it('连接失败不写入正文，保留已有日志并展示可重试反馈', async () => {
    const wrapper = await render(vi.fn().mockResolvedValue(history('actual output\n')), vi.fn().mockRejectedValue(new Error('private transport detail')))
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('actual output')
    expect(wrapper.text()).toContain('无法连接实时日志')
    expect(wrapper.text()).not.toContain('private transport detail')
    expect(wrapper.findAll('button').some(button => button.text() === '重试')).toBe(true)
  })
  it('暂停冻结显示但保留到达内容，恢复后可复制完整正文', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const wrapper = await render(vi.fn().mockResolvedValue(history('first\n')))
    await flushPromises()
    await wrapper.get('[aria-label="暂停"]').trigger('click')
    Source.instances[0]!.message('next\n', 10)
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('first')
    await wrapper.get('[aria-label="继续"]').trigger('click')
    expect(wrapper.get('pre').text()).toBe('first\nnext')
    await wrapper.setProps({ compact: true })
    await wrapper.findAll('button').find(button => button.text() === '复制')!.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('first\nnext')
  })
  it('预览按100行裁切而非100个分片，复制失败保持真实反馈', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: vi.fn().mockRejectedValue(new Error('denied')) }, configurable: true })
    const text = Array.from({ length: 120 }, (_, i) => `line-${i}`).join('\n') + '\n'
    const wrapper = await render(vi.fn().mockResolvedValue(history(text)))
    await wrapper.setProps({ compact: true })
    await flushPromises()
    const visible = wrapper.get('pre').text().split('\n')
    expect(visible).toHaveLength(100)
    expect(visible[0]).toBe('line-20')
    await wrapper.findAll('button').find(button => button.text() === '复制')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('复制失败，请重试')
    expect(wrapper.text()).not.toContain('已复制')
  })
  it('无权限响应同时隐藏暂停快照，不继续暴露旧正文', async () => {
    const get = vi.fn().mockResolvedValueOnce(history('private output\n')).mockResolvedValueOnce(history('private output\n')).mockRejectedValueOnce({ response: { status: 403 } })
    const wrapper = await render(get)
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    await flushPromises()
    await wrapper.get('[aria-label="暂停"]').trigger('click')
    Source.instances[0]!.dispatchEvent(new Event('error'))
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '重试')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('pre').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('private output')
    expect(wrapper.text()).toContain(zhCN.training_core.jobDetail.accessDenied)
  })
  it('历史窗口截断时说明可见范围与导出边界', async () => {
    const payload = history('first\nsecond\n')
    const wrapper = await render(vi.fn().mockResolvedValue({ ...payload, data: { ...payload.data, truncated: true } }))
    await flushPromises()
    expect(wrapper.text()).toContain('仅显示最近 2 行日志，导出内容限于当前窗口。')
  })
})
