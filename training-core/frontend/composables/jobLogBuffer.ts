import { cloneTerminalState, initialTerminalState, parseTerminal, type LogSpan, type LogStyle, type TerminalState, type TerminalToken } from './jobLogTerminal.ts'
export const MAX_JOB_LOG_LINES = 5000
export const MAX_JOB_LOG_CHARACTERS = 1024 * 1024
const MAX_JOB_LOG_CHUNKS = 5000
const MAX_LINE_STYLES = 256
const MAX_WINDOW_STYLES = 10000
type LogStream = 'stdout' | 'stderr'
export interface JobLogLine { key?: string; text: string; preparation: boolean; stream?: LogStream; executionId?: string; gapSize?: number; spans?: LogSpan[] }
type Range = { start: number; end: number; style: LogStyle; key: string }
type ActiveLineSlot = { line: Line; key: string; order: number; stream: LogStream; executionId?: string }
type BufferedChunk = { text: string; stream: LogStream; preparation: boolean; executionId?: string; gapSize?: number }
const graphemeSegmenter = typeof Intl.Segmenter === 'function' ? new Intl.Segmenter(undefined, { granularity: 'grapheme' }) : null
function graphemes(text: string): string[] {
  return graphemeSegmenter ? Array.from(graphemeSegmenter.segment(text), item => item.segment) : Array.from(text)
}


class Line {
  text = ''
  private ranges: Range[] = []
  private cursor = 0
  private pendingCr = false
  private preparation = true
  private sourceSeen = false
  private styleBudget = true

  get hasContent(): boolean { return this.text.length > 0 }

  consume(token: TerminalToken, preparation: boolean): boolean {
    if (token.kind === 'lf') {
      this.pendingCr = false
      this.preparation &&= preparation
      return true
    }
    if (token.kind === 'cr') {
      this.cursor = 0
      this.pendingCr = true
      return false
    }
    this.preparation &&= preparation
    if (token.kind === 'backspace') {
      if (!this.pendingCr && this.cursor > 0) this.cursor -= graphemes(this.text.slice(0, this.cursor)).at(-1)?.length ?? 0
      return false
    }
    if (token.kind === 'erase') {
      this.pendingCr = false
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
    // A CR followed by text (not LF) overwrites the active progress line cleanly
    // without leaving trailing remnants from a previously longer progress bar.
    if (this.pendingCr) {
      this.text = ''
      this.ranges = []
      this.cursor = 0
      this.styleBudget = true
      this.pendingCr = false
    }
    this.sourceSeen = true
    const start = this.cursor, written = token.text
    const end = start + written.length
    if (start < this.text.length) {
      const overwritten = graphemes(this.text.slice(start)).slice(0, graphemes(written).length).join('')
      const oldEnd = start + overwritten.length
      const delta = end - oldEnd
      this.erase(start, oldEnd)
      if (delta) for (const range of this.ranges) {
        if (range.start >= oldEnd) { range.start += delta; range.end += delta }
      }
      this.text = this.text.slice(0, start) + written + this.text.slice(oldEnd)
    } else this.text += written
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
  private readonly chunks = new Map<number, BufferedChunk>()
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
  private terminalExecutionIds: Partial<Record<LogStream, string>> = {}
  private parsedExecutionIds: Partial<Record<LogStream, string>> = {}

  // Incremental parsing state: tail appends parse only the newly arrived chunk
  // in O(chunk.length); head eviction, out-of-order insertion, or limit expansion
  // marks parsedDirty and rebuilds once on the next snapshot.
  private parsedStates: Record<LogStream, TerminalState> = { stdout: initialTerminalState(), stderr: initialTerminalState() }
  private activeLines: Record<LogStream, ActiveLineSlot> = {
    stdout: { line: new Line(), key: '', order: 0, stream: 'stdout' },
    stderr: { line: new Line(), key: '', order: 0, stream: 'stderr' },
  }
  private committedRecords: JobLogLine[] = []
  private committedCount = 0
  private committedStyles = 0
  private committedStyleHead = 0
  private activeOrder = 0
  private parsedDirty = false

  get firstSequence(): number | null { return this.offsets[0] ?? null }
  get lastSequence(): number | null { return this.offsets.at(-1) ?? null }

  private resetParsedState(): void {
    this.parsedStates = {
      stdout: cloneTerminalState(this.terminalStates.stdout),
      stderr: cloneTerminalState(this.terminalStates.stderr),
    }
    this.parsedExecutionIds = { ...this.terminalExecutionIds }
    this.activeLines = {
      stdout: { line: new Line(), key: '', order: 0, stream: 'stdout' },
      stderr: { line: new Line(), key: '', order: 0, stream: 'stderr' },
    }
    this.committedRecords = []
    this.committedCount = 0
    this.committedStyles = 0
    this.committedStyleHead = 0
    this.activeOrder = 0
    this.parsedDirty = false
  }

  private commitLine(line: Line, key: string, stream: LogStream, executionId?: string, gapSize?: number): void {
    const record = { ...line.record(true), key, stream, ...(executionId ? { executionId } : {}), ...(gapSize ? {gapSize} : {}) }
    const slot = this.committedCount % this.maxLines
    this.committedStyles -= this.committedRecords[slot]?.spans?.length ?? 0
    this.committedRecords[slot] = record
    this.committedStyles += record.spans?.length ?? 0
    this.committedCount++
    this.committedStyleHead = Math.max(this.committedStyleHead, this.committedCount - this.maxLines)
    while (this.committedStyles > MAX_WINDOW_STYLES && this.committedStyleHead < this.committedCount) {
      const old = this.committedRecords[this.committedStyleHead++ % this.maxLines]!
      this.committedStyles -= old.spans?.length ?? 0
      delete old.spans
    }
  }

  private consumeChunkIntoState(offset: number, chunk: BufferedChunk): void {
    const active = this.activeLines[chunk.stream]
    if (chunk.gapSize !== undefined) {
      if (active.key && active.line.hasContent) this.commitLine(active.line, active.key, chunk.stream, active.executionId)
      const marker = new Line()
      marker.consume({ kind: 'text', text: chunk.text }, false)
      this.commitLine(marker, `${offset}:gap`, chunk.stream, chunk.executionId, chunk.gapSize)
      active.line = new Line(); active.key = ''; active.order = 0; active.executionId = chunk.executionId
      this.parsedStates[chunk.stream] = initialTerminalState()
      this.parsedExecutionIds[chunk.stream] = chunk.executionId
      return
    }
    if (active.key && active.executionId !== chunk.executionId) {
      if (active.line.hasContent) this.commitLine(active.line, active.key, chunk.stream, active.executionId)
      active.line = new Line(); active.key = ''; active.order = 0
    }
    if (!chunk.preparation && this.parsedExecutionIds[chunk.stream] !== chunk.executionId) {
      this.parsedStates[chunk.stream] = initialTerminalState()
      this.parsedExecutionIds[chunk.stream] = chunk.executionId
    }
    active.executionId = chunk.executionId
    let lineIndex = 0
    parseTerminal(chunk.text, chunk.preparation ? initialTerminalState() : this.parsedStates[chunk.stream], token => {
      // Trusted preparation stages are literal display text and never emit
      // terminal styling or overwrite a previous process log with CR / EL.
      if (chunk.preparation && (token.kind === 'erase' || token.kind === 'cr' || token.kind === 'backspace')) return
      if (!active.key) {
        active.key = `${offset}:${lineIndex}`
        active.order = ++this.activeOrder
      }
      if (active.line.consume(token, chunk.preparation)) {
        this.commitLine(active.line, active.key, chunk.stream, active.executionId)
        active.line = new Line()
        active.key = ''
        active.order = 0
        lineIndex++
      }
    })
  }

  private rebuildParsedState(): void {
    this.resetParsedState()
    for (const offset of this.offsets) {
      this.consumeChunkIntoState(offset, this.chunks.get(offset)!)
    }
  }

  /** Expand only for explicitly requested history; normal live log bursts remain a bounded tail. */
  retainHistoryPage(chunks: readonly { text: string; offset: number }[]): void {
    const missing = chunks.filter(chunk => chunk.offset > this.clearedThrough && !this.chunks.has(chunk.offset))
    if (!missing.length) return
    if (missing.some(chunk => chunk.offset <= this.discardedThrough)) {
      this.discardedThrough = this.clearedThrough
      this.terminalStates = { stdout: initialTerminalState(), stderr: initialTerminalState() }
      this.terminalExecutionIds = {}
      this.parsedDirty = true
    }
    this.maxCharacters += missing.reduce((count, chunk) => count + chunk.text.length, 0)
    this.maxChunks += missing.length
    const previousMaxLines = this.maxLines
    for (const { text } of missing) {
      this.maxLines++
      for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 10) this.maxLines++
    }
    if (this.maxLines !== previousMaxLines && this.committedCount > 0) this.parsedDirty = true
  }

  append(text: string, offset: number, stream: LogStream = 'stdout', preparation = false, executionId?: string, gapSize?: number): boolean {
    if (!text || offset <= this.discardedThrough) return false
    const existing = this.chunks.get(offset)
    if (existing) {
      if (!existing.executionId && executionId && existing.text === text && existing.stream === stream && existing.preparation === preparation && existing.gapSize === gapSize) {
        existing.executionId = executionId
        this.parsedDirty = true
        return true
      }
      return false
    }
    const isTail = this.offsets.length === 0 || offset > this.offsets[this.offsets.length - 1]!
    const chunk: BufferedChunk = { text, stream, preparation, executionId, gapSize }
    this.chunks.set(offset, chunk)
    this.characters += text.length
    this.latestOffset = Math.max(this.latestOffset, offset)
    if (isTail) {
      this.offsets.push(offset)
    } else {
      let low = 0, high = this.offsets.length
      while (low < high) {
        const middle = (low + high) >>> 1
        if (this.offsets[middle]! < offset) low = middle + 1
        else high = middle
      }
      this.offsets.splice(low, 0, offset)
    }
    let evicted = false
    while (this.characters > this.maxCharacters || this.offsets.length > this.maxChunks) {
      evicted = true
      const oldest = this.offsets[0]!
      const evictedChunk = this.chunks.get(oldest)!
      if (this.offsets.length === 1) {
        let cut = evictedChunk.text.length - this.maxCharacters
        const first = evictedChunk.text.charCodeAt(cut)
        if (first >= 0xdc00 && first <= 0xdfff) cut++
        this.consumeEvicted(evictedChunk, evictedChunk.text.slice(0, cut))
        this.chunks.set(oldest, { ...evictedChunk, text: evictedChunk.text.slice(cut) })
        this.characters -= cut
        this.discardedThrough = Math.max(this.discardedThrough, oldest - 1)
        this.limited = true
        break
      }
      this.offsets.shift()
      this.consumeEvicted(evictedChunk, evictedChunk.text)
      this.characters -= evictedChunk.text.length
      this.chunks.delete(oldest)
      this.discardedThrough = Math.max(this.discardedThrough, oldest)
      this.limited = true
    }
    if (!this.parsedDirty && isTail && !evicted) {
      this.consumeChunkIntoState(offset, chunk)
    } else {
      this.parsedDirty = true
    }
    return true
  }

  private consumeEvicted(chunk: BufferedChunk, text: string): void {
    if (chunk.preparation) return
    if (chunk.gapSize !== undefined) {
      this.terminalStates[chunk.stream] = initialTerminalState()
      this.terminalExecutionIds[chunk.stream] = chunk.executionId
      return
    }
    if (this.terminalExecutionIds[chunk.stream] !== chunk.executionId) {
      this.terminalStates[chunk.stream] = initialTerminalState()
      this.terminalExecutionIds[chunk.stream] = chunk.executionId
    }
    parseTerminal(text, this.terminalStates[chunk.stream])
  }

  snapshot(): { lines: string[]; truncated: boolean } {
    const view = this.snapshotWithSource()
    return { lines: view.lines, truncated: view.truncated }
  }

  snapshotWithSource(): { lines: string[]; records: JobLogLine[]; truncated: boolean } {
    if (this.parsedDirty) this.rebuildParsedState()
    const start = this.committedCount > this.maxLines ? this.committedCount % this.maxLines : 0
    const committedVisible = start
      ? this.committedRecords.slice(start).concat(this.committedRecords.slice(0, start))
      : this.committedRecords.slice()
    const activeEntries: ActiveLineSlot[] = []
    if (this.activeLines.stdout.line.hasContent) activeEntries.push(this.activeLines.stdout)
    if (this.activeLines.stderr.line.hasContent) activeEntries.push(this.activeLines.stderr)
    activeEntries.sort((a, b) => a.order - b.order)
    const activeRecords = activeEntries.map(entry => ({ ...entry.line.record(true), key: entry.key, stream: entry.stream, ...(entry.executionId ? { executionId: entry.executionId } : {}) }))
    const totalCount = this.committedCount + activeRecords.length
    const combined = activeRecords.length ? committedVisible.concat(activeRecords) : committedVisible
    const visible = combined.length > this.maxLines ? combined.slice(-this.maxLines) : combined
    return { lines: visible.map(record => record.text), records: visible, truncated: this.limited || totalCount > this.maxLines }
  }

  clear(): void {
    for (const offset of this.offsets) {
      const chunk = this.chunks.get(offset)!
      this.consumeEvicted(chunk, chunk.text)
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
    this.resetParsedState()
  }

  reset(): void {
    this.clear()
    this.terminalStates = { stdout: initialTerminalState(), stderr: initialTerminalState() }
    this.terminalExecutionIds = {}
    this.latestOffset = -1
    this.discardedThrough = -1
    this.clearedThrough = -1
    this.resetParsedState()
  }
}
