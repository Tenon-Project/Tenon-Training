import { cloneTerminalState, initialTerminalState, parseTerminal, type LogSpan, type LogStyle, type TerminalState, type TerminalToken } from './jobLogTerminal.ts'
export const MAX_JOB_LOG_LINES = 5000
export const MAX_JOB_LOG_CHARACTERS = 1024 * 1024
const MAX_JOB_LOG_CHUNKS = 5000
const MAX_LINE_STYLES = 256
const MAX_WINDOW_STYLES = 10000
type LogStream = 'stdout' | 'stderr'
export interface JobLogLine { key?: string; text: string; preparation: boolean; spans?: LogSpan[] }
type Range = { start: number; end: number; style: LogStyle; key: string }

class Line {
  text = ''
  private ranges: Range[] = []
  private cursor = 0
  private preparation = true
  private sourceSeen = false
  private styleBudget = true

  consume(token: TerminalToken, preparation: boolean): boolean {
    if (token.kind === 'lf') {
      this.preparation &&= preparation
      return true
    }
    if (token.kind === 'cr') { this.cursor = 0; return false }
    this.preparation &&= preparation
    if (token.kind === 'erase') {
      if (token.mode === 0) {
        this.text = this.text.slice(0, this.cursor)
        this.erase(this.cursor, Infinity)
      } else if (token.mode === 1) {
        const end = Math.min(this.cursor + 1, this.text.length)
        this.text = ' '.repeat(end) + this.text.slice(end)
        this.erase(0, end)
      } else {
        this.text = ''
        this.cursor = 0
        this.ranges = []
      }
      return false
    }
    if (token.kind !== 'text') return false
    this.sourceSeen = true
    const start = this.cursor, written = token.text
    const end = start + written.length
    if (start < this.text.length) this.erase(start, end)
    let suffix = this.text.slice(end)
    // A partially overwritten UTF-16 surrogate pair must not leave an
    // isolated surrogate in visible/copy/export text.
    if (suffix.charCodeAt(0) >= 0xdc00 && suffix.charCodeAt(0) <= 0xdfff) suffix = ' ' + suffix.slice(1)
    this.text = start === this.text.length ? this.text + written : this.text.slice(0, start) + written + suffix
    this.cursor = end
    if (!preparation && token.style && this.styleBudget) {
      const key = JSON.stringify(token.style)
      const range = { start, end, style: token.style, key }
      const last = this.ranges.at(-1)
      if (last && last.end === start && last.key === key) last.end = end
      else if (last && last.end > start) {
        const index = this.ranges.findIndex(r => r.start >= end)
        this.ranges.splice(index < 0 ? this.ranges.length : index, 0, range)
      } else this.ranges.push(range)
      if (this.ranges.length > MAX_LINE_STYLES) { this.ranges = []; this.styleBudget = false }
    }
    return false
  }

  // Preserve untouched styled suffixes on a CR overwrite; do not erase a completed line.
  private erase(start: number, end: number): void {
    this.ranges = this.ranges.flatMap(r => {
      if (r.start >= end || r.end <= start) return [r]
      const pieces: Range[] = []
      if (r.start < start) pieces.push({ ...r, end: start })
      if (r.end > end) pieces.push({ ...r, start: end })
      return pieces
    })
  }

  record(allowStyle: boolean): JobLogLine {
    const record: JobLogLine = { text: this.text, preparation: this.sourceSeen && this.preparation }
    if (!allowStyle || record.preparation || !this.ranges.length) return record
    const spans: LogSpan[] = []
    let cursor = 0
    for (const range of this.ranges) {
      if (cursor < range.start) spans.push({ text: this.text.slice(cursor, range.start) })
      spans.push({ text: this.text.slice(range.start, range.end), style: range.style })
      cursor = range.end
    }
    if (cursor < this.text.length) spans.push({ text: this.text.slice(cursor) })
    record.spans = spans
    return record
  }
}

export class JobLogBuffer {
  private readonly chunks = new Map<number, { text: string; stream: LogStream; preparation: boolean }>()
  private offsets: number[] = []
  private characters = 0
  private discardedThrough = -1
  private clearedThrough = -1
  private maxCharacters = MAX_JOB_LOG_CHARACTERS
  private maxChunks = MAX_JOB_LOG_CHUNKS
  private maxLines = MAX_JOB_LOG_LINES
  private latestOffset = -1
  private limited = false
  private terminalStates: Record<LogStream, TerminalState> = { stdout: initialTerminalState(), stderr: initialTerminalState() }

  get firstSequence(): number | null { return this.offsets[0] ?? null }
  get lastSequence(): number | null { return this.offsets.at(-1) ?? null }

  /** Expand only for explicitly requested history; normal live log bursts remain a bounded tail. */
  retainHistoryPage(chunks: readonly { text: string; offset: number }[]): void {
    const missing = chunks.filter(chunk => chunk.offset > this.clearedThrough && !this.chunks.has(chunk.offset))
    if (!missing.length) return
    if (missing.some(chunk => chunk.offset <= this.discardedThrough)) {
      this.discardedThrough = this.clearedThrough
      this.terminalStates = { stdout: initialTerminalState(), stderr: initialTerminalState() }
    }
    this.maxCharacters += missing.reduce((count, chunk) => count + chunk.text.length, 0)
    this.maxChunks += missing.length
    for (const { text } of missing) {
      this.maxLines++
      for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 10) this.maxLines++
    }
  }

  append(text: string, offset: number, stream: LogStream = 'stdout', preparation = false): boolean {
    if (!text || offset <= this.discardedThrough || this.chunks.has(offset)) return false
    this.chunks.set(offset, { text, stream, preparation })
    this.characters += text.length
    this.latestOffset = Math.max(this.latestOffset, offset)
    let low = 0, high = this.offsets.length
    while (low < high) {
      const middle = (low + high) >>> 1
      if (this.offsets[middle]! < offset) low = middle + 1
      else high = middle
    }
    this.offsets.splice(low, 0, offset)
    while (this.characters > this.maxCharacters || this.offsets.length > this.maxChunks) {
      const oldest = this.offsets[0]!
      const chunk = this.chunks.get(oldest)!
      if (this.offsets.length === 1) {
        let cut = chunk.text.length - this.maxCharacters
        const first = chunk.text.charCodeAt(cut)
        if (first >= 0xdc00 && first <= 0xdfff) cut++
        if (!chunk.preparation) parseTerminal(chunk.text.slice(0, cut), this.terminalStates[chunk.stream])
        this.chunks.set(oldest, { text: chunk.text.slice(cut), stream: chunk.stream, preparation: chunk.preparation })
        this.characters -= cut
        this.discardedThrough = Math.max(this.discardedThrough, oldest - 1)
        this.limited = true
        break
      }
      this.offsets.shift()
      if (!chunk.preparation) parseTerminal(chunk.text, this.terminalStates[chunk.stream])
      this.characters -= chunk.text.length
      this.chunks.delete(oldest)
      this.discardedThrough = Math.max(this.discardedThrough, oldest)
      this.limited = true
    }
    return true
  }

  snapshot(): { lines: string[]; truncated: boolean } {
    const view = this.snapshotWithSource()
    return { lines: view.lines, truncated: view.truncated }
  }

  snapshotWithSource(): { lines: string[]; records: JobLogLine[]; truncated: boolean } {
    const states = { stdout: cloneTerminalState(this.terminalStates.stdout), stderr: cloneTerminalState(this.terminalStates.stderr) }
    const records: JobLogLine[] = []
    let line = new Line(), lineKey = '', styles = 0, count = 0, styleHead = 0
    const finish = () => {
      const record = { ...line.record(true), key: lineKey }
      const slot = count % this.maxLines
      styles -= records[slot]?.spans?.length ?? 0
      records[slot] = record
      styles += record.spans?.length ?? 0
      count++
      styleHead = Math.max(styleHead, count - this.maxLines)
      while (styles > MAX_WINDOW_STYLES && styleHead < count) {
        const old = records[styleHead++ % this.maxLines]!
        styles -= old.spans?.length ?? 0
        delete old.spans
      }
      line = new Line()
      lineKey = ''
    }
    for (const offset of this.offsets) {
      const chunk = this.chunks.get(offset)!
      let lineIndex = 0
      parseTerminal(chunk.text, chunk.preparation ? initialTerminalState() : states[chunk.stream], token => {
        // Trusted preparation stages are literal display text and never emit
        // terminal styling or overwrite a previous process log with CR / EL.
        if (chunk.preparation && (token.kind === 'erase' || token.kind === 'cr')) return
        if (!lineKey) lineKey = `${offset}:${lineIndex}`
        if (line.consume(token, chunk.preparation)) { finish(); lineIndex++ }
      })
    }
    if (line.text.length) finish()
    const start = count > this.maxLines ? count % this.maxLines : 0
    const visible = start ? records.slice(start).concat(records.slice(0, start)) : records
    return { lines: visible.map(record => record.text), records: visible, truncated: this.limited || count > this.maxLines }
  }

  clear(): void {
    for (const offset of this.offsets) {
      const chunk = this.chunks.get(offset)!
      if (!chunk.preparation) parseTerminal(chunk.text, this.terminalStates[chunk.stream])
    }
    this.chunks.clear()
    this.offsets = []
    this.characters = 0
    this.discardedThrough = this.latestOffset
    this.clearedThrough = this.latestOffset
    this.maxCharacters = MAX_JOB_LOG_CHARACTERS
    this.maxChunks = MAX_JOB_LOG_CHUNKS
    this.maxLines = MAX_JOB_LOG_LINES
    this.limited = false
  }

  reset(): void {
    this.clear()
    this.terminalStates = { stdout: initialTerminalState(), stderr: initialTerminalState() }
    this.latestOffset = -1
    this.discardedThrough = -1
    this.clearedThrough = -1
  }
}
