export const MAX_JOB_LOG_LINES = 5000
export const MAX_JOB_LOG_CHARACTERS = 1024 * 1024
const MAX_JOB_LOG_CHUNKS = 5000
const ESC = String.fromCharCode(27), BEL = String.fromCharCode(7)
type LogStream = 'stdout' | 'stderr'
type TerminalState = 'text' | 'escape' | 'csi' | 'osc' | 'oscEscape'

function displayText(text: string, initial: TerminalState): { text: string; state: TerminalState } {
  if (initial === 'text' && !text.includes(ESC)) return { text, state: 'text' }
  let state = initial, result = ''
  for (const char of text) {
    if (state === 'text') {
      if (char === ESC) state = 'escape'
      else result += char
    } else if (state === 'escape') {
      state = char === '[' ? 'csi' : char === ']' ? 'osc' : 'text'
    } else if (state === 'csi') {
      if (char >= '@' && char <= '~') state = 'text'
    } else if (state === 'osc') {
      if (char === BEL) state = 'text'
      else if (char === ESC) state = 'oscEscape'
    } else {
      state = char === '\\' || char === BEL ? 'text' : char === ESC ? 'oscEscape' : 'osc'
    }
  }
  return { text: result, state }
}

export class JobLogBuffer {
  private readonly chunks = new Map<number, { text: string; stream: LogStream }>()
  private offsets: number[] = []
  private characters = 0
  private discardedThrough = -1
  private latestOffset = -1
  private limited = false
  private terminalStates: Record<LogStream, TerminalState> = { stdout: 'text', stderr: 'text' }

  append(text: string, offset: number, stream: LogStream = 'stdout'): void {
    if (!text || offset <= this.discardedThrough || this.chunks.has(offset)) return
    this.chunks.set(offset, { text, stream })
    this.characters += text.length
    this.latestOffset = Math.max(this.latestOffset, offset)
    let low = 0, high = this.offsets.length
    while (low < high) {
      const middle = (low + high) >>> 1
      if (this.offsets[middle]! < offset) low = middle + 1
      else high = middle
    }
    this.offsets.splice(low, 0, offset)
    while (this.characters > MAX_JOB_LOG_CHARACTERS || this.offsets.length > MAX_JOB_LOG_CHUNKS) {
      const oldest = this.offsets[0]!
      const chunk = this.chunks.get(oldest)!
      if (this.offsets.length === 1) {
        let cut = chunk.text.length - MAX_JOB_LOG_CHARACTERS
        const first = chunk.text.charCodeAt(cut)
        if (first >= 0xdc00 && first <= 0xdfff) cut++
        this.terminalStates[chunk.stream] = displayText(chunk.text.slice(0, cut), this.terminalStates[chunk.stream]).state
        this.chunks.set(oldest, { text: chunk.text.slice(cut), stream: chunk.stream })
        this.characters -= cut
        this.discardedThrough = Math.max(this.discardedThrough, oldest - 1)
        this.limited = true
        break
      }
      this.offsets.shift()
      this.terminalStates[chunk.stream] = displayText(chunk.text, this.terminalStates[chunk.stream]).state
      this.characters -= chunk.text.length
      this.chunks.delete(oldest)
      this.discardedThrough = Math.max(this.discardedThrough, oldest)
      this.limited = true
    }
  }

  snapshot(): { lines: string[]; truncated: boolean } {
    const states = { ...this.terminalStates }
    const text = this.offsets.map(offset => {
      const chunk = this.chunks.get(offset)!
      const displayed = displayText(chunk.text, states[chunk.stream])
      states[chunk.stream] = displayed.state
      return displayed.text
    }).join('').replace(/\r\n?/g, '\n')
    const lines = text ? text.split('\n') : []
    if (lines.at(-1) === '') lines.pop()
    return { lines: lines.slice(-MAX_JOB_LOG_LINES), truncated: this.limited || lines.length > MAX_JOB_LOG_LINES }
  }

  clear(): void {
    for (const offset of this.offsets) {
      const chunk = this.chunks.get(offset)!
      this.terminalStates[chunk.stream] = displayText(chunk.text, this.terminalStates[chunk.stream]).state
    }
    this.chunks.clear()
    this.offsets = []
    this.characters = 0
    this.discardedThrough = this.latestOffset
    this.limited = false
  }

  reset(): void {
    this.clear()
    this.terminalStates = { stdout: 'text', stderr: 'text' }
    this.latestOffset = -1
    this.discardedThrough = -1
  }
}
