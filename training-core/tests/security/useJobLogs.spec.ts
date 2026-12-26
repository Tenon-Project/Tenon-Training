import { defineComponent, h, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useJobLogs } from '../../frontend/composables/useJobLogs.ts'

const A = 'f0050000-0000-4000-8000-000000000001', B = 'f0050000-0000-4000-8000-000000000002'
class Source extends EventTarget {
  static instances: Source[] = []
  closed = false
  constructor(readonly url: string) { super(); Source.instances.push(this) }
  close(): void { this.closed = true }
  message(id: string, text: string, offset: number, seq = offset, stream = 'stdout'): void {
    this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ stream_id: `plugin/training-core/jobs/${id}/all`, seq, event_type: 'training.log.chunk', data: { text, offset, seq, job_id: id, stream } }) }))
  }
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}
const history = (id = A, text = '', offset = 0, seq = offset) => ({ status: 1, data: { job_id: id, stream: 'all', chunks: text ? [{ text, offset, seq, available: true, stream: 'stdout' }] : [] } })
const historyChunks = (...texts: string[]) => ({ status: 1, data: { job_id: A, stream: 'all', chunks: texts.map((text, offset) => ({ text: `${text}\n`, offset: offset * 100, seq: offset * 100, available: true, stream: 'stdout' })) } })
const ticket = (id = A) => ({ status: 1, data: { stream_id: `jobs/${id}/all`, url: `/streams/${id}/sse?ws_ticket=fixture`, expires_at: Math.floor(Date.now() / 1000) + 60 } })
const wrappers: Array<ReturnType<typeof mount>> = []
function setup(get = vi.fn().mockResolvedValue(history()), post = vi.fn().mockResolvedValue(ticket()), finished = ref(false)) {
  const id = ref(A)
  const allowed = ref(true)
  let logs!: ReturnType<typeof useJobLogs>
  const wrapper = mount(defineComponent({ setup() { logs = useJobLogs(id, finished); return () => h('pre', logs.lines.value.join('\n')) } }), {
    global: { provide: { httpClient: { get, post }, pluginSDK: { pluginId: 'training-core' }, pluginFrontendHost: { hasPermission: () => allowed.value } } },
  })
  wrappers.push(wrapper)
  return { id, logs, get, post, wrapper, allowed, finished }
}
beforeEach(() => { vi.useFakeTimers(); Source.instances = []; vi.stubGlobal('EventSource', Source) })
afterEach(() => { wrappers.splice(0).forEach(wrapper => wrapper.unmount()); vi.useRealTimers(); vi.unstubAllGlobals() })

describe('任务日志读取与资源隔离', () => {
  it('已结束任务只读历史，进入终态关闭订阅并补齐最终正文', async () => {
    const get = vi.fn().mockResolvedValueOnce(historyChunks('initial'))
      .mockResolvedValueOnce(historyChunks('initial')).mockResolvedValueOnce(historyChunks('initial', 'final'))
    const { logs, post, finished } = setup(get, undefined, ref(true))
    await flushPromises()
    expect(logs.lines.value).toEqual(['initial'])
    expect(post).not.toHaveBeenCalled()
    expect(Source.instances).toHaveLength(0)
    expect(logs.loading.value).toBe(false)
    expect(logs.status.value).toBe('closed')
    finished.value = false
    await flushPromises()
    const source = Source.instances[0]!
    expect(post).toHaveBeenCalledTimes(1)
    finished.value = true
    await flushPromises()
    expect(source.closed).toBe(false)
    await vi.advanceTimersByTimeAsync(2500)
    await flushPromises()
    expect(source.closed).toBe(true)
    expect(logs.lines.value).toEqual(['initial', 'final'])
    expect(logs.status.value).toBe('closed')
    expect(post).toHaveBeenCalledTimes(1)
    source.message(A, 'late event\n', 200)
    expect(logs.lines.value).toEqual(['initial', 'final'])
  })
  it('合并两路输出，以持久序号区分相同字节偏移并在重放时去重', async () => {
    const { logs, get, post } = setup()
    await flushPromises()
    expect(get.mock.calls[0]![0]).toContain('/logs?stream=all')
    expect(post.mock.calls[0]![1]).toEqual({ stream: 'all' })
    const source = Source.instances[0]!
    source.message(A, 'started\n', 0, 1)
    source.message(A, 'failure\n', 0, 2, 'stderr')
    source.message(A, 'failure\n', 0, 2, 'stderr')
    source.message(A, 'invalid\n', 0, 3, 'all')
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toEqual(['started', 'failure'])
  })
  it('历史与实时交错的终端控制序列只作用于原日志流', async () => {
    const initial = { status: 1, data: { job_id: A, stream: 'all', chunks: [
      { text: '\u001b]0;title', offset: 0, seq: 0, available: true, stream: 'stdout' },
      { text: 'CRITICAL ERROR\n', offset: 0, seq: 1, available: true, stream: 'stderr' },
    ] } }
    const { logs } = setup(vi.fn().mockResolvedValue(initial))
    await flushPromises()
    expect(logs.lines.value).toEqual(['CRITICAL ERROR'])
    Source.instances[0]!.message(A, '\u0007ready\n', 10, 2, 'stdout')
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toEqual(['CRITICAL ERROR', 'ready'])
  })
  it('新的执行从零偏移开始时按持久序号接收，重连不丢失或重复', async () => {
    const { logs } = setup(vi.fn().mockResolvedValue(history(A, 'old execution\n', 0, 0)))
    await flushPromises()
    const source = Source.instances[0]!
    source.message(A, 'new execution\n', 0, 100)
    source.message(A, 'new execution\n', 0, 100)
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toEqual(['old execution', 'new execution'])
  })
  it('首次订阅打开后补读历史，覆盖历史读取与订阅之间的间隙', async () => {
    const get = vi.fn().mockResolvedValueOnce(historyChunks('before')).mockResolvedValueOnce(historyChunks('before', 'during'))
    const { logs } = setup(get)
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    Source.instances[0]!.message(A, 'after\n', 200)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(logs.lines.value).toEqual(['before', 'during', 'after'])
  })

  it('自动重连补回断线持久日志，并与补读期间到达的实时分片去重排序', async () => {
    const pending = deferred<ReturnType<typeof historyChunks>>()
    const get = vi.fn().mockResolvedValueOnce(historyChunks('before')).mockResolvedValueOnce(historyChunks('before')).mockReturnValueOnce(pending.promise)
    const { logs } = setup(get)
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('error'))
    await vi.advanceTimersByTimeAsync(1000)
    Source.instances[1]!.dispatchEvent(new Event('open'))
    Source.instances[1]!.message(A, 'after\n', 200)
    expect(logs.loading.value).toBe(true)
    pending.resolve(historyChunks('before', 'during', 'after'))
    await flushPromises()
    expect(logs.lines.value).toEqual(['before', 'during', 'after'])
    expect(logs.loading.value).toBe(false)
  })

  it('补读期间多次重连串行合并为后续一次读取，清空水位不被历史重放重置', async () => {
    const pending = deferred<ReturnType<typeof historyChunks>>()
    const get = vi.fn().mockResolvedValueOnce(historyChunks('before')).mockReturnValueOnce(pending.promise).mockResolvedValueOnce(historyChunks('before', 'during', 'after'))
    const { logs } = setup(get)
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    logs.clear()
    Source.instances[0]!.dispatchEvent(new Event('error'))
    await vi.advanceTimersByTimeAsync(1000)
    Source.instances[1]!.dispatchEvent(new Event('open'))
    expect(get).toHaveBeenCalledTimes(2)
    pending.resolve(historyChunks('before', 'during'))
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(3)
    expect(logs.lines.value).toEqual(['during', 'after'])
    expect(logs.cleared.value).toBe(false)
  })

  it('补读失败保留正文并警告，后续重连成功清除警告', async () => {
    const get = vi.fn().mockResolvedValueOnce(historyChunks('before')).mockRejectedValueOnce(new Error('storage unavailable')).mockResolvedValueOnce(historyChunks('before', 'during'))
    const { logs } = setup(get)
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    await flushPromises()
    expect(logs.historyFailed.value).toBe(true)
    expect(logs.lines.value).toEqual(['before'])
    Source.instances[0]!.dispatchEvent(new Event('error'))
    await vi.advanceTimersByTimeAsync(1000)
    Source.instances[1]!.dispatchEvent(new Event('open'))
    await flushPromises()
    expect(logs.lines.value).toEqual(['before', 'during'])
    expect(logs.historyFailed.value).toBe(false)
  })

  it.each(['switch', 'permission', 'unmount'])('挂起补读在会话失效后不能写入 %s', async mode => {
    const pending = deferred<ReturnType<typeof historyChunks>>()
    const get = vi.fn().mockResolvedValueOnce(historyChunks('private')).mockReturnValueOnce(pending.promise).mockResolvedValueOnce(history(B, 'new\n'))
    const { id, logs, allowed, wrapper } = setup(get, vi.fn().mockResolvedValueOnce(ticket(A)).mockResolvedValue(ticket(B)))
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    if (mode === 'switch') id.value = B
    else if (mode === 'permission') allowed.value = false
    else wrapper.unmount()
    await flushPromises()
    expect(get.mock.calls[1]![1].signal.aborted).toBe(true)
    pending.resolve(historyChunks('private', 'late private'))
    await flushPromises()
    expect(logs.lines.value).toEqual(mode === 'switch' ? ['new'] : [])
  })

  it('同一流内也拒绝控制消息、错误任务或不一致序号', async () => {
    const { logs } = setup()
    await flushPromises()
    const source = Source.instances[0]!
    for (const event of [
      { event_type: 'error', seq: 0, data: { text: 'control error', offset: 0, seq: 0, job_id: A, stream: 'stdout' } },
      { event_type: 'training.log.chunk', seq: 0, data: { text: 'other job', offset: 0, seq: 0, job_id: B, stream: 'stdout' } },
      { event_type: 'training.log.chunk', seq: 0, data: { text: 'invalid stream', offset: 0, seq: 0, job_id: A, stream: 'terminal' } },
      { event_type: 'training.log.chunk', seq: 1, data: { text: 'bad sequence', offset: 0, seq: 0, job_id: A, stream: 'stdout' } },
    ]) source.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ ...event, stream_id: `plugin/training-core/jobs/${A}/all` }) }))
    expect(logs.lines.value).toEqual([])
    source.message(A, 'actual\n', 0)
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toEqual(['actual'])
  })

  it('权限撤销立即清空正文并关闭旧源，恢复后只接受重新授权的读取', async () => {
    const get = vi.fn().mockResolvedValueOnce(history(A, 'private\n')).mockResolvedValueOnce(history(A, 'fresh\n'))
    const { logs, allowed, post } = setup(get)
    await flushPromises()
    const old = Source.instances[0]!
    allowed.value = false
    expect(logs.lines.value).toEqual([])
    expect(logs.accessError.value).toBe('denied')
    expect(old.closed).toBe(true)
    old.message(A, 'late secret\n', 12)
    allowed.value = true
    await flushPromises()
    expect(logs.lines.value).toEqual(['fresh'])
    expect(post).toHaveBeenCalledTimes(2)
  })

  it('权限撤销再恢复后，挂起的旧历史不能污染新会话', async () => {
    const old = deferred<ReturnType<typeof history>>()
    const { logs, allowed, get } = setup(vi.fn().mockImplementationOnce(() => old.promise).mockResolvedValueOnce(history(A, 'fresh\n')))
    allowed.value = false
    allowed.value = true
    await flushPromises()
    old.resolve(history(A, 'old secret\n'))
    await flushPromises()
    expect(logs.lines.value).toEqual(['fresh'])
    expect(get.mock.calls[0]![1].signal.aborted).toBe(true)
  })

  it.each(['relative', 'credentials', 'fragment', 'expired', 'control'])('拒绝不符合实际票据契约的URL或时效 %s', async mode => {
    const payload = ticket()
    if (mode === 'relative') payload.data.url = '@external.example/stream'
    if (mode === 'credentials') {
      const url = new URL('/stream', window.location.origin)
      url.username = 'user'; url.password = 'password'
      payload.data.url = url.href
    }
    if (mode === 'fragment') payload.data.url = '/stream#fragment'
    if (mode === 'expired') payload.data.expires_at = Math.floor(Date.now() / 1000)
    if (mode === 'control') payload.data.url = '/stream\n'
    const { logs } = setup(undefined, vi.fn().mockResolvedValue(payload))
    await flushPromises()
    expect(Source.instances).toHaveLength(0)
    expect(logs.status.value).toBe('reconnecting')
  })

  it('真实分片按行合并，历史与实时重复offset去重，缓存最多5000行', async () => {
    const { logs } = setup(vi.fn().mockResolvedValue(history(A, 'first\npar')))
    await flushPromises()
    const source = Source.instances[0]!
    source.message(A, 'first\npar', 0)
    source.message(B, 'foreign\n', 1)
    source.message(A, 'tial\nnext\n', 9)
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toEqual(['first', 'partial', 'next'])
    source.message(A, Array.from({ length: 6000 }, (_, i) => `line-${i}`).join('\n') + '\n', 20)
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toHaveLength(5000)
    expect(logs.lines.value[0]).toBe('line-1000')
    expect(logs.truncated.value).toBe(true)
  })
  it('切换任务中止历史读取，旧响应不能写入新任务', async () => {
    const old = deferred<ReturnType<typeof history>>()
    const get = vi.fn().mockImplementationOnce(() => old.promise).mockResolvedValueOnce(history(B, 'new\n'))
    const { id, logs, post } = setup(get, vi.fn().mockResolvedValue(ticket(B)))
    id.value = B
    await flushPromises()
    old.resolve(history(A, 'old\n'))
    await flushPromises()
    expect(get.mock.calls[0]![1].signal.aborted).toBe(true)
    expect(logs.lines.value).toEqual(['new'])
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[0]![2].signal.aborted).toBe(true)
    expect(post.mock.calls[1]![0]).toContain(B)
  })
  it('切换任务后迟到的旧票据不能打开订阅', async () => {
    const old = deferred<ReturnType<typeof ticket>>()
    const get = vi.fn().mockResolvedValueOnce(history()).mockResolvedValueOnce(history(B))
    const post = vi.fn().mockImplementationOnce(() => old.promise).mockResolvedValueOnce(ticket(B))
    const { id } = setup(get, post)
    await flushPromises()
    id.value = B
    await flushPromises()
    old.resolve(ticket(A))
    await flushPromises()
    expect(Source.instances).toHaveLength(1)
    expect(Source.instances[0]!.url).toContain(B)
  })
  it('卸载期间的票据与消息不能恢复订阅', async () => {
    const old = deferred<ReturnType<typeof ticket>>()
    const { wrapper, post } = setup(undefined, vi.fn().mockImplementation(() => old.promise))
    await flushPromises()
    wrapper.unmount()
    old.resolve(ticket())
    await flushPromises()
    await vi.advanceTimersByTimeAsync(60000)
    expect(Source.instances).toHaveLength(0)
    expect(post).toHaveBeenCalledTimes(1)
  })
  it('历史返回其他任务时显示失败而不当成空日志', async () => {
    const { logs } = setup(vi.fn().mockResolvedValue(history(B, 'foreign\n')))
    await flushPromises()
    expect(logs.historyFailed.value).toBe(true)
    expect(logs.lines.value).toEqual([])
  })
  it('历史无权限时取消并行票据并拒绝后续读取', async () => {
    const { logs, post } = setup(vi.fn().mockRejectedValue({ response: { status: 403 } }))
    await flushPromises()
    expect(logs.accessError.value).toBe('denied')
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0]![2].signal.aborted).toBe(true)
    expect(logs.lines.value).toEqual([])
    expect(Source.instances.every(source => source.closed)).toBe(true)
  })
  it('已登记但对象不可用的日志不能当成真实空态', async () => {
    const { logs } = setup(vi.fn().mockResolvedValue({ status: 1, data: { job_id: A, stream: 'all', chunks: [{ offset: 0, text: '', available: false }] } }))
    await flushPromises()
    expect(logs.historyFailed.value).toBe(true)
  })
  it('票据403清除已读内容并停止自动重试', async () => {
    const { logs, post } = setup(vi.fn().mockResolvedValue(history(A, 'private\n')), vi.fn().mockRejectedValue({ response: { status: 403 } }))
    await flushPromises()
    await vi.advanceTimersByTimeAsync(60000)
    expect(logs.accessError.value).toBe('denied')
    expect(logs.lines.value).toEqual([])
    expect(post).toHaveBeenCalledTimes(1)
    expect(Source.instances).toHaveLength(0)
  })
  it('断流重新获取票据，旧源事件不写入新源', async () => {
    const { logs, post } = setup()
    await flushPromises()
    const old = Source.instances[0]!
    old.dispatchEvent(new Event('error'))
    expect(logs.status.value).toBe('reconnecting')
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    old.message(A, 'old\n', 0)
    Source.instances[1]!.message(A, 'current\n', 1)
    await vi.advanceTimersByTimeAsync(100)
    expect(logs.lines.value).toEqual(['current'])
  })
  it('手动重试保留有效正文且重复点击不并行读取', async () => {
    const pending = deferred<ReturnType<typeof history>>()
    const get = vi.fn().mockResolvedValueOnce(history(A, 'actual\n')).mockResolvedValueOnce(history(A, 'actual\n')).mockImplementationOnce(() => pending.promise)
    const { logs } = setup(get)
    await flushPromises()
    Source.instances[0]!.dispatchEvent(new Event('open'))
    await flushPromises()
    logs.retry()
    logs.retry()
    expect(get).toHaveBeenCalledTimes(3)
    expect(logs.lines.value).toEqual(['actual'])
    pending.resolve(history(A, 'actual\n'))
    await flushPromises()
    expect(logs.lines.value).toEqual(['actual'])
  })
  it.each(['other-stream', 'external-origin'])('无效票据不能发起订阅 %s', async mode => {
    const payload = ticket()
    if (mode === 'other-stream') payload.data.stream_id = `jobs/${B}/stdout`
    else payload.data.url = 'https://untrusted.example.invalid/stream'
    const { logs } = setup(undefined, vi.fn().mockResolvedValue(payload))
    await flushPromises()
    expect(logs.status.value).toBe('reconnecting')
    expect(Source.instances).toHaveLength(0)
    expect(logs.lines.value).toEqual([])
  })
})
