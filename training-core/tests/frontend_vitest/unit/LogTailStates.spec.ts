import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import { ref, type Ref } from 'vue'
import * as components from 'vuetify/components'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import LogTail from '@plugin/components/LogTail.vue'
import zhCN from '@plugin/i18n/zh-CN.json'

const id = 'f0050000-0000-4000-8000-000000000001'
const history = (text = '') => ({ status: 1, data: { job_id: id, stream: 'all', chunks: text ? [{ text, offset: 0, seq: 0, available: true, stream: 'stdout' }] : [] } })
class Source extends EventTarget {
  static instances: Source[] = []
  constructor() { super(); Source.instances.push(this) }
  close(): void {}
  message(text: string, offset: number, seq = offset, payloadSeq = seq, stream: 'stdout' | 'stderr' = 'stdout', preparationKind: 'stage' | 'installer' | null = null): void {
    this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ stream_id: `plugin/training-core/jobs/${id}/all`, seq, event_type: 'training.log.chunk', data: { text, offset, seq: payloadSeq, job_id: id, stream, preparation: preparationKind !== null, preparation_kind: preparationKind } }) }))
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
    await vi.advanceTimersByTimeAsync(100)
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('first execution\nsecond execution')
  })
  it('真实日志事件合同保留初始化阶段、安装输出、训练正文及错误', async () => {
    const wrapper = await render()
    await flushPromises()
    const source = Source.instances[0]!
    source.dispatchEvent(new Event('open'))
    await flushPromises()
    source.message('[TENON_PREP_V1] {"stage":"node_allocated"}\n', 0, 0, 0, 'stdout', 'stage')
    source.message('Collecting verified-package\n', 20000000, 1, 1, 'stdout', 'installer')
    source.message('[TENON_PREP_V1] {"stage":"prepare_complete"}\n', 90000000, 2, 2, 'stdout', 'stage')
    source.message('epoch 1\n', 0, 3)
    source.message('RuntimeError: CUDA OOM\n', 0, 4, 4, 'stderr')
    source.message('[TENON_PREP_V1] {"stage":"prepare_failed"}\n', 12, 5, 5, 'stdout')
    await vi.advanceTimersByTimeAsync(100)
    await flushPromises()
    const text = wrapper.get('pre').text()
    expect(text.split('\n')).toEqual([
      '[环境准备] 节点已分配，开始准备运行环境',
      'Collecting verified-package',
      '[环境准备] 环境准备完成',
      'epoch 1',
      'RuntimeError: CUDA OOM',
      '[TENON_PREP_V1] {"stage":"prepare_failed"}',
    ])
  })
  it('主日志精简可信内部统计、保留实际输出顺序与重试，原始全量导出不按窗口重组', async () => {
    const raw = '[TENON_PREP_V1] {"stage":"code_extracted"}\n[TENON_PREP_V1] {"stage":"venv_create","state":"finished","exit":0}\nERROR: actual installer error\nepoch 1\n'
    const get = vi.fn((url: string) => Promise.resolve(url.includes('/logs/export') ? new Blob([raw], { type: 'text/plain;charset=utf-8' }) : history()))
    const wrapper = await render(get)
    await flushPromises()
    const source = Source.instances[0]!
    source.dispatchEvent(new Event('open'))
    await flushPromises()
    function stage(value: Record<string, unknown>, seq: number): void {
      source.message('[TENON_PREP_V1] ' + JSON.stringify(value) + '\n', seq, seq, seq, 'stdout', 'stage')
    }
    const quiet = { stage: 'venv_create', state: 'finished', elapsed: 2, stdout: 0, stderr: 0, skipped: 0, exit: 0, timeout: false }
    stage({ stage: 'node_allocated' }, 0)
    stage({ stage: 'code_verified', size_bytes: 2048 }, 1)
    stage({ stage: 'code_extracted' }, 2)
    stage({ stage: 'venv_create' }, 3)
    stage(quiet, 4)
    stage({ stage: 'pip_install' }, 5)
    source.message('Collecting real-package\n', 20000000, 6, 6, 'stdout', 'installer')
    source.message('ERROR: actual installer error\n', 20000001, 7, 7, 'stderr', 'installer')
    stage({ ...quiet, stage: 'pip_install', exit: 1 }, 8)
    stage({ stage: 'prepare_failed', reason: 'package_install' }, 9)
    stage({ stage: 'node_allocated' }, 10)
    source.message('[TENON_PREP_V1] ' + JSON.stringify({ stage: 'venv_create' }) + '\n', 0, 11)
    stage({ stage: 'pip_complete' }, 12)
    stage({ stage: 'prepare_complete' }, 13)
    source.message('epoch 1\n', 1, 14)
    await vi.advanceTimersByTimeAsync(100)
    await flushPromises()
    expect(wrapper.get('pre').text().split('\n')).toEqual([
      '[环境准备] 节点已分配，开始准备运行环境',
      '[环境准备] 代码下载及摘要校验完成 — 2048 字节',
      '[环境准备] 开始离线安装 Python 依赖',
      'Collecting real-package',
      'ERROR: actual installer error',
      '[环境准备] 开始离线安装 Python 依赖：失败（退出码 1）',
      '[环境准备] Python 依赖安装失败',
      '[环境准备] 节点已分配，开始准备运行环境',
      '[TENON_PREP_V1] {"stage":"venv_create"}',
      '[环境准备] Python 依赖安装成功',
      '[环境准备] 环境准备完成',
      'epoch 1',
    ])
    const create = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:fixture')
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    try {
      await wrapper.findAll('button').find(button => button.text() === '导出日志')!.trigger('click')
      await flushPromises()
      const blob = create.mock.calls[0]![0] as Blob
      expect(await blob.text()).toBe(raw)
      expect(get.mock.calls.some(([url]) => url.includes('/logs/export'))).toBe(true)
      expect(revoke).toHaveBeenCalledWith('blob:fixture')
    } finally {
      create.mockRestore(); revoke.mockRestore(); click.mockRestore()
    }
  })

  it('仅可信内部记录的结束任务可导出，且不谎称没有历史', async () => {
    const payload = history('[TENON_PREP_V1] {"stage":"venv_create"}\n')
    const chunks = payload.data.chunks.map(chunk => ({ ...chunk, preparation: true, preparation_kind: 'stage' }))
    const wrapper = await render(vi.fn().mockResolvedValue({ ...payload, data: { ...payload.data, chunks } }), undefined, undefined, true)
    await flushPromises()
    expect(wrapper.find('pre').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('暂无日志记录')
    expect(wrapper.findAll('button').find(button => button.text() === '导出日志')!.attributes('disabled')).toBeUndefined()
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
    await vi.advanceTimersByTimeAsync(100)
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
    await vi.advanceTimersByTimeAsync(100)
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
  it('历史窗口只显示实际正文和导出操作，不显示冗长窗口说明', async () => {
    const payload = history('first\nsecond\n')
    const wrapper = await render(vi.fn().mockResolvedValue({ ...payload, data: { ...payload.data, truncated: true } }))
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('first\nsecond')
    expect(wrapper.text()).not.toContain('日志窗口保留')
    expect(wrapper.findAll('button').find(button => button.text() === '导出日志')!.attributes('disabled')).toBeUndefined()
  })
})

const paged = (seqs: number[], direction: 'latest' | 'before' | 'after', more: boolean, jobId = id) => ({
  status: 1, data: {
    job_id: jobId, stream: 'all',
    chunks: seqs.map(seq => ({ seq, offset: seq, text: `line-${seq}\n`, available: true, stream: 'stdout' })),
    has_more: more,
    next_before_seq: direction !== 'after' && more ? seqs[0] : null,
    next_after_seq: direction === 'after' && more ? seqs.at(-1) : null,
    truncated: more,
  },
})
const query = (url: string) => new URL(url, 'https://fixture.invalid').searchParams

describe('日志真实游标分页', () => {
  it('历史首屏未完成时实时日志可先显示，按after补洞并去重', async () => {
    let finish!: (value: ReturnType<typeof paged>) => void
    const pending = new Promise<ReturnType<typeof paged>>(resolve => { finish = resolve })
    const get = vi.fn((url: string) => query(url).has('after_seq') ? Promise.resolve(paged([42, 43], 'after', false)) : pending)
    const wrapper = await render(get)
    await flushPromises()
    expect(Source.instances).toHaveLength(1)
    expect(query(get.mock.calls[0]![0]).get('limit')).toBe('1000')
    const source = Source.instances[0]!
    source.dispatchEvent(new Event('open'))
    source.message('line-43\n', 0, 43)
    await vi.advanceTimersByTimeAsync(100)
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('line-43')
    finish(paged([40, 41], 'latest', true))
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('line-40\nline-41\nline-42\nline-43')
    expect(get.mock.calls.some(([url]) => query(url).get('after_seq') === '41')).toBe(true)
  })

  it('更早分页单飞、逐页游标、真实最早停止，保留顺序', async () => {
    let resolve!: (value: ReturnType<typeof paged>) => void
    const pending = new Promise<ReturnType<typeof paged>>(done => { resolve = done })
    const get = vi.fn((url: string) => {
      const before = query(url).get('before_seq')
      if (before === '40') return pending
      if (before === '20') return Promise.resolve(paged([0, 1], 'before', false))
      return Promise.resolve(paged([40, 41], 'latest', true))
    })
    const wrapper = await render(get, undefined, undefined, true)
    await flushPromises()
    const older = () => wrapper.findAll('button').find(button => button.text() === '加载更早日志')!
    expect(wrapper.get('pre').text()).toBe('line-40\nline-41')
    await older().trigger('click')
    await older().trigger('click')
    expect(get.mock.calls.filter(([url]) => query(url).get('before_seq') === '40')).toHaveLength(1)
    resolve(paged([20, 21], 'before', true))
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('line-20\nline-21\nline-40\nline-41')
    await older().trigger('click')
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('line-0\nline-1\nline-20\nline-21\nline-40\nline-41')
    expect(older()).toBeUndefined()
    expect(get.mock.calls.filter(([url]) => query(url).has('before_seq'))).toHaveLength(2)
  })

  it('较早分页失败保留现有正文，重试相同游标，切任务迟响应不污染', async () => {
    let failures = 0
    let resolve!: (value: ReturnType<typeof paged>) => void
    const pending = new Promise<ReturnType<typeof paged>>(done => { resolve = done })
    const other = 'f0050000-0000-4000-8000-000000000002'
    const get = vi.fn((url: string) => {
      if (url.includes(other)) return Promise.resolve(paged([5], 'latest', false, other))
      if (query(url).get('before_seq') === '40') {
        if (failures++ === 0) return Promise.reject({ response: { status: 503 } })
        return pending
      }
      return Promise.resolve(paged([40, 41], 'latest', true))
    })
    const wrapper = await render(get, undefined, undefined, true)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '加载更早日志')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('line-40\nline-41')
    await wrapper.findAll('button').find(button => button.text() === '重试')!.trigger('click')
    await flushPromises()
    expect(get.mock.calls.filter(([url]) => query(url).get('before_seq') === '40')).toHaveLength(2)
    await wrapper.setProps({ jobId: other })
    await flushPromises()
    resolve(paged([20, 21], 'before', false))
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('line-5')
  })

  it('首屏按1000分块窗口立即显示，不预加载历史；显式向上读取后保留完整顺序', async () => {
    const get = vi.fn((url:string) => {
      const before=query(url).get('before_seq')
      if (before==='16') return Promise.resolve(paged(Array.from({length:16},(_,i)=>i),'before',false))
      return Promise.resolve(paged(Array.from({length:16},(_,i)=>i+16),'latest',true))
    })
    const wrapper=await render(get,undefined,undefined,true)
    await flushPromises()
    expect(wrapper.get('pre').text().split('\n')).toHaveLength(16)
    expect(get).toHaveBeenCalledTimes(1)
    expect(query(get.mock.calls[0]![0]).get('limit')).toBe('1000')
    expect(get.mock.calls.some(([url])=>query(url).has('before_seq'))).toBe(false)
    await wrapper.findAll('button').find(button=>button.text()==='加载更早日志')!.trigger('click')
    await flushPromises()
    expect(query(get.mock.calls[1]![0]).get('limit')).toBe('1000')
    const lines=wrapper.get('pre').text().split('\n')
    expect(lines).toHaveLength(32)
    expect(lines[0]).toBe('line-0')
    expect(lines.at(-1)).toBe('line-31')
  })

  it('顶部向上滚轮即可触发加载更早日志（即使当前内容未超出容器高度）', async () => {
    const get = vi.fn((url: string) => {
      const before = query(url).get('before_seq')
      if (before === '40') return Promise.resolve(paged([38, 39], 'before', false))
      return Promise.resolve(paged([40, 41], 'latest', true))
    })
    const wrapper = await render(get, undefined, undefined, true)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    await wrapper.get('pre').trigger('wheel', { deltaY: -40 })
    await flushPromises()
    expect(get.mock.calls.some(([url]) => query(url).get('before_seq') === '40')).toBe(true)
    expect(wrapper.get('pre').text()).toBe('line-38\nline-39\nline-40\nline-41')
  })

  it('容忍后端 available=false 占位分块，展示提示而不整页失败', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        job_id: id,
        stream: 'all',
        chunks: [
          { seq: 0, offset: 0, text: 'before\n', available: true, stream: 'stdout' },
          { seq: 1, offset: 7, text: '', available: false, stream: 'stdout' },
          { seq: 2, offset: 15, text: 'after\n', available: true, stream: 'stdout' },
        ],
        has_more: false,
        next_before_seq: null,
        next_after_seq: null,
        truncated: false,
      },
    })
    const wrapper = await render(get, undefined, undefined, true)
    await flushPromises()
    expect(wrapper.get('pre').text()).toBe('before\n[该段日志暂不可用]\nafter')
    expect(wrapper.text()).not.toContain('历史日志加载失败')
  })

  it('SSE 连续序号空洞时 catchup 走 800ms 去抖且使用大页，避免请求风暴', async () => {
    const get = vi.fn((url: string) => {
      if (query(url).has('after_seq')) return Promise.resolve(paged([11, 12, 13, 14, 15], 'after', false))
      return Promise.resolve(paged([10], 'latest', false))
    })
    await render(get)
    await flushPromises()
    const source = Source.instances[0]!
    source.dispatchEvent(new Event('open'))
    await flushPromises()
    const afterBefore = get.mock.calls.filter(([url]) => query(url).has('after_seq')).length
    // Burst of 5 gapped events within the debounce window
    source.message('line-12\n', 12, 12)
    source.message('line-13\n', 13, 13)
    source.message('line-14\n', 14, 14)
    source.message('line-15\n', 15, 15)
    await flushPromises()
    // Should not fire 4 immediate HTTP requests
    const afterBurst = get.mock.calls.filter(([url]) => query(url).has('after_seq')).length
    expect(afterBurst - afterBefore).toBeLessThanOrEqual(1)
    await vi.advanceTimersByTimeAsync(900)
    await flushPromises()
    const afterCalls = get.mock.calls.filter(([url]) => query(url).has('after_seq'))
    expect(afterCalls.some(([url]) => query(url).get('limit') === '200')).toBe(true)
  })

  it('终态切换延迟关闭 SSE 并执行补偿 catchup，不丢失最后几行日志', async () => {
    const get = vi.fn((url: string) => {
      if (query(url).has('after_seq')) return Promise.resolve(paged([2, 3], 'after', false))
      return Promise.resolve(paged([0, 1], 'latest', false))
    })
    const closeSpy = vi.spyOn(Source.prototype, 'close')
    const wrapper = await render(get)
    await flushPromises()
    const source = Source.instances[0]!
    source.dispatchEvent(new Event('open'))
    await flushPromises()
    closeSpy.mockClear()

    await wrapper.setProps({ finished: true })
    await flushPromises()
    // SSE must stay open during the terminal drain window
    expect(closeSpy).not.toHaveBeenCalled()
    source.message('final traceback line\n', 4, 4, 4, 'stderr')
    await vi.advanceTimersByTimeAsync(100)
    await flushPromises()
    expect(wrapper.get('pre').text()).toContain('final traceback line')

    // After drain window (~2.5s), SSE closes and final catchup runs
    await vi.advanceTimersByTimeAsync(2600)
    await flushPromises()
    expect(closeSpy).toHaveBeenCalled()
    closeSpy.mockRestore()
  })

  it('加载更早日志按钮在内容可滚动时仍常驻顶部，导出优先调用后端全量导出 API', async () => {
    const exportBlob = new Blob(['full-export-line-1\nfull-export-line-2\n'], { type: 'text/plain;charset=utf-8' })
    const get = vi.fn((url: string) => {
      if (url.includes('/logs/export')) return Promise.resolve(exportBlob)
      return Promise.resolve(paged([40, 41], 'latest', true))
    })
    const wrapper = await render(get, undefined, undefined, true)
    await flushPromises()
    // Simulate scrollable container
    const pre = wrapper.get('pre').element
    Object.defineProperty(pre, 'scrollHeight', { value: 2000, configurable: true })
    Object.defineProperty(pre, 'clientHeight', { value: 400, configurable: true })
    await wrapper.get('pre').trigger('scroll')
    await flushPromises()
    // Button must remain visible even when scrollable is true
    expect(wrapper.findAll('button').some(button => button.text() === '加载更早日志')).toBe(true)

    const create = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:full-export')
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    try {
      await wrapper.findAll('button').find(button => button.text() === '导出日志')!.trigger('click')
      await flushPromises()
      expect(get.mock.calls.some(([url]) => url.includes('/logs/export'))).toBe(true)
      const blob = create.mock.calls[0]![0] as Blob
      expect(await blob.text()).toBe('full-export-line-1\nfull-export-line-2\n')
    } finally {
      create.mockRestore(); revoke.mockRestore(); click.mockRestore()
    }
  })

  it('后端全量导出失败时提示重试，不将已加载窗口伪装为全量', async () => {
    const get=vi.fn((url:string)=>url.includes('/logs/export')?Promise.reject(new Error('network error')):Promise.resolve(paged([40,41],'latest',true)))
    const wrapper=await render(get,undefined,undefined,true)
    await flushPromises()
    const create=vi.spyOn(URL,'createObjectURL').mockReturnValue('blob:must-not-exist')
    try {
      await wrapper.findAll('button').find(button=>button.text()==='导出日志')!.trigger('click')
      await flushPromises()
      expect(wrapper.text()).toContain('全量日志导出失败，请重试。')
      expect(create).not.toHaveBeenCalled()
      expect(wrapper.get('pre').text()).toContain('line-40')
    } finally {create.mockRestore()}
  })

  it.each([401,403,404])('导出访问拒绝%s立即清理窗口和流，不回退已加载日志', async code=>{
    const get=vi.fn((url:string)=>url.includes('/logs/export')?Promise.reject({response:{status:code}}):Promise.resolve(paged([40,41],'latest',true)))
    const wrapper=await render(get)
    await flushPromises()
    const create=vi.spyOn(URL,'createObjectURL').mockReturnValue('blob:must-not-exist')
    const close=vi.spyOn(Source.prototype,'close')
    try{
      await wrapper.findAll('button').find(button=>button.text()==='导出日志')!.trigger('click')
      await flushPromises()
      expect(create).not.toHaveBeenCalled()
      expect(wrapper.find('pre').exists()).toBe(false)
      expect(close).toHaveBeenCalled()
      expect(wrapper.findAll('button').find(button=>button.text()==='导出日志')!.attributes('disabled')).toBeDefined()
    }finally{create.mockRestore();close.mockRestore()}
  })

  it.each(['permission','switch'])('导出期间%s变化会取消请求并拒绝迟到文件',async change=>{
    let finish!: (value: Blob)=>void
    const pending=new Promise<Blob>(resolve=>{finish=resolve})
    let signal:AbortSignal|undefined
    const allowed=ref(true)
    const get=vi.fn((url:string,config?:{signal?:AbortSignal})=>{
      if(url.includes('/logs/export')){signal=config?.signal;return pending}
      return Promise.resolve(paged([40,41],'latest',true))
    })
    const wrapper=await render(get,undefined,allowed,true)
    await flushPromises()
    const create=vi.spyOn(URL,'createObjectURL').mockReturnValue('blob:must-not-exist')
    try{
      await wrapper.findAll('button').find(button=>button.text()==='导出日志')!.trigger('click')
      await flushPromises()
      expect(signal).toBeDefined()
      if(change==='permission')allowed.value=false
      else await wrapper.setProps({jobId:'f0050000-0000-4000-8000-000000000002'})
      expect(signal?.aborted).toBe(true)
      finish(new Blob(['private-late-content'],{type:'text/plain'}))
      await flushPromises()
      expect(create).not.toHaveBeenCalled()
      expect(wrapper.text()).not.toContain('private-late-content')
    }finally{create.mockRestore()}
  })
})
