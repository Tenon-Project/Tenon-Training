import { describe, expect, it } from 'vitest'
import { JobLogBuffer, MAX_JOB_LOG_CHARACTERS, MAX_JOB_LOG_LINES } from '@plugin/composables/jobLogBuffer.ts'

describe('任务日志尾部窗口', () => {
  it('清空保留每流控制状态，切换任务才重置解析状态', () => {
    const buffer = new JobLogBuffer()
    buffer.append('\u001b]0;title', 0, 'stdout')
    buffer.append('\u001b[3', 1, 'stderr')
    buffer.clear()
    buffer.append('1mERROR\n', 2, 'stderr')
    buffer.append('hidden\u0007ready\n', 3, 'stdout')
    expect(buffer.snapshot().lines).toEqual(['ERROR', 'ready'])
    buffer.append('\u001b]title', 4)
    buffer.reset()
    buffer.append('new job\n', 0)
    expect(buffer.snapshot().lines).toEqual(['new job'])
  })
  it('分片数和字符数截断保留控制码状态，迟到旧分片不能恢复已丢弃正文', () => {
    const buffer = new JobLogBuffer()
    buffer.append('\u001b]0;title', 0)
    for (let index = 1; index < 5000; index++) buffer.append('error\n', index, 'stderr')
    buffer.append('hidden\u0007ready\n', 5000)
    const view = buffer.snapshot()
    expect(view.lines).toHaveLength(5000)
    expect(view.lines.at(-1)).toBe('ready')
    expect(view.truncated).toBe(true)
    buffer.reset()
    buffer.append('\u001b]0;' + 'x'.repeat(MAX_JOB_LOG_CHARACTERS) + '\u0007visible\n', 2)
    buffer.append('late old\n', 1)
    expect(buffer.snapshot()).toEqual({ lines: ['visible'], truncated: true })
  })
  it('两路交错输出时，跨分片控制序列不能吞掉另一日志流的正文', () => {
    const buffer = new JobLogBuffer()
    buffer.append('\u001b]0;title', 0, 'stdout')
    buffer.append('CRITICAL ERROR\n', 1, 'stderr')
    buffer.append('\u0007ready\n', 2, 'stdout')
    expect(buffer.snapshot().lines).toEqual(['CRITICAL ERROR', 'ready'])
    buffer.reset()
    buffer.append('\u001b[3', 0, 'stdout')
    buffer.append('1mERROR\n', 1, 'stderr')
    buffer.append('1mready\u001b[0m\n', 2, 'stdout')
    expect(buffer.snapshot().lines).toEqual(['1mERROR', 'ready'])
  })
  it('显示时移除跨分片终端控制码，保留普通正文和原始文本边界', () => {
    const buffer = new JobLogBuffer()
    buffer.append('\u001b[3', 0)
    buffer.append('1m错误\u001b[0m\n\u001b]8;;https://example.test\u0007链接\u001b]8;;\u0007\n<img>\n', 1)
    expect(buffer.snapshot().lines).toEqual(['错误', '链接', '<img>'])
  })
  it('跨分片退格按可见字素回退并覆盖，不修改另一输出流', () => {
    const buffer = new JobLogBuffer()
    buffer.append('A😀中', 0, 'stdout')
    buffer.append('\b\b', 1, 'stdout')
    buffer.append('E\n', 2, 'stderr')
    buffer.append('B\n', 3, 'stdout')
    expect(buffer.snapshot().lines).toEqual(['E', 'AB中'])
    buffer.reset()
    buffer.append('a👩‍💻', 0)
    buffer.append('\b', 1)
    expect(buffer.snapshot().lines).toEqual(['a👩‍💻'])
    buffer.append('新\n', 2)
    expect(buffer.snapshot().lines).toEqual(['a新'])
  })
  it('execution switches flush partial lines and never attribute old text to another attempt', () => {
    const buffer = new JobLogBuffer()
    buffer.append('unknown', 0, 'stdout')
    buffer.append('first', 1, 'stdout', false, 'exec-a')
    buffer.append('\x1b[3', 2, 'stdout', false, 'exec-a')
    buffer.append('fresh\n', 3, 'stdout', false, 'exec-b')
    const records = buffer.snapshotWithSource().records
    expect(records.map(row=>[row.text,row.executionId])).toEqual([
      ['unknown',undefined],['first','exec-a'],['fresh','exec-b'],
    ])
    buffer.reset()
    buffer.append('duplicate\n', 0)
    expect(buffer.append('duplicate\n', 0, 'stdout', false, 'exec-a')).toBe(true)
    expect(buffer.snapshotWithSource().records[0]?.executionId).toBe('exec-a')
    expect(buffer.append('duplicate\n', 0, 'stdout', false, 'exec-b')).toBe(false)
  })
  it('按偏移排序去重，正确拼接跨分片正文和CRLF', () => {
    const buffer = new JobLogBuffer()
    buffer.append('second\r', 6)
    buffer.append('first\n', 0)
    buffer.append('\nthird', 13)
    buffer.append('duplicate', 6)
    expect(buffer.snapshot().lines).toEqual(['first', 'second', 'third'])
  })

  it('长单行按字符限制，按行显示窗口且明确截断', () => {
    const buffer = new JobLogBuffer()
    buffer.append('x'.repeat(MAX_JOB_LOG_CHARACTERS * 2), 0)
    expect(buffer.snapshot().lines[0]).toHaveLength(MAX_JOB_LOG_CHARACTERS)
    expect(buffer.snapshot().truncated).toBe(true)
    buffer.reset()
    buffer.append(Array.from({ length: MAX_JOB_LOG_LINES + 1 }, (_, i) => `line-${i}`).join('\n'), 0)
    expect(buffer.snapshot().lines).toHaveLength(MAX_JOB_LOG_LINES)
    expect(buffer.snapshot().lines[0]).toBe('line-1')
    expect(buffer.snapshot().truncated).toBe(true)
  })

  it('清空后旧分片重放不恢复正文，切任务reset重新接受偏移零', () => {
    const buffer = new JobLogBuffer()
    buffer.append('old\n', 0)
    buffer.clear()
    buffer.append('replayed\n', 0)
    expect(buffer.snapshot().lines).toEqual([])
    buffer.append('new\n', 4)
    expect(buffer.snapshot().lines).toEqual(['new'])
    buffer.reset()
    buffer.append('other job\n', 0)
    expect(buffer.snapshot().lines).toEqual(['other job'])
  })

  it('总字符预算驱逐旧分片，不把迟到旧分片插回窗口', () => {
    const buffer = new JobLogBuffer()
    buffer.append('a'.repeat(MAX_JOB_LOG_CHARACTERS / 2), 0)
    buffer.append('b'.repeat(MAX_JOB_LOG_CHARACTERS / 2), 1)
    buffer.append('latest\n', 2)
    const view = buffer.snapshot()
    expect(view.lines.join('\n').length).toBeLessThanOrEqual(MAX_JOB_LOG_CHARACTERS)
    expect(view.truncated).toBe(true)
    buffer.append('late-old', 0)
    expect(buffer.snapshot()).toEqual(view)
  })
})

describe('显式请求的历史页缓冲', () => {
  it('向上加载不会被自动尾窗立即截断，已存在行key稳定，清除后不复活', () => {
    const buffer = new JobLogBuffer()
    buffer.append('latest\n', 20)
    const key = buffer.snapshotWithSource().records[0]!.key
    const text = Array.from({ length: MAX_JOB_LOG_LINES + 1 }, (_, i) => `old-${i}\n`).join('')
    buffer.retainHistoryPage([{ text, offset: 10 }])
    buffer.append(text, 10)
    const view = buffer.snapshotWithSource()
    expect(view.lines[0]).toBe('old-0')
    expect(view.lines.at(-1)).toBe('latest')
    expect(view.records.at(-1)!.key).toBe(key)
    buffer.clear()
    buffer.retainHistoryPage([{ text, offset: 10 }])
    expect(buffer.append(text, 10)).toBe(false)
    expect(buffer.snapshot().lines).toEqual([])
  })
})

describe('跨流隔离、进度条清尾与增量解析一致性', () => {
  it('stdout JSON 指标与 stderr tqdm CR 进度条各自独立缓冲，互不覆盖混排', () => {
    const buffer = new JobLogBuffer()
    buffer.append('\r 40%|####      | 40/100 [00:04<00:06]', 0, 'stderr')
    buffer.append('{"step": 1, "loss": 0.5}\n', 1, 'stdout')
    buffer.append('\r 80%|########  | 80/100 [00:08<00:02]', 2, 'stderr')
    buffer.append('{"step": 2, "loss": 0.3}\n', 3, 'stdout')
    expect(buffer.snapshot().lines).toEqual([
      '{"step": 1, "loss": 0.5}',
      '{"step": 2, "loss": 0.3}',
      ' 80%|########  | 80/100 [00:08<00:02]',
    ])
  })

  it('CR 重写更短内容时彻底清尾不留残影，CRLF 保持原行完整', () => {
    const buffer = new JobLogBuffer()
    buffer.append('100%|##########| 100/100 [00:10<00:00, 10.0it/s]\r10%|#|\r\nnext\n', 0, 'stderr')
    expect(buffer.snapshot().lines).toEqual(['10%|#|', 'next'])
  })

  it('增量尾部追加与乱序全量重建产生完全一致的行与 key', () => {
    const chunks: Array<{ text: string; offset: number; stream: 'stdout' | 'stderr' }> = [
      { text: 'boot\n', offset: 0, stream: 'stdout' },
      { text: '\rprogress 10%', offset: 1, stream: 'stderr' },
      { text: 'epoch 1 ', offset: 2, stream: 'stdout' },
      { text: '\rprogress 50%', offset: 3, stream: 'stderr' },
      { text: 'loss=0.4\n', offset: 4, stream: 'stdout' },
      { text: '\rprogress 100%\n', offset: 5, stream: 'stderr' },
      { text: 'done\n', offset: 6, stream: 'stdout' },
    ]
    const incremental = new JobLogBuffer()
    for (const chunk of chunks) {
      incremental.append(chunk.text, chunk.offset, chunk.stream)
      incremental.snapshotWithSource()
    }
    const rebuilt = new JobLogBuffer()
    for (const chunk of [...chunks].reverse()) {
      rebuilt.append(chunk.text, chunk.offset, chunk.stream)
    }
    expect(incremental.snapshotWithSource()).toEqual(rebuilt.snapshotWithSource())
  })
})
