// A deliberately small, output-only terminal parser. No cursor addressing, URL,
// HTML, clipboard, conceal, blink or other device commands are interpreted.
export type LogStyle = {
  color?: string
  backgroundColor?: string
  fontWeight?: 'bold'
  fontStyle?: 'italic'
  textDecorationLine?: 'underline' | 'line-through' | 'underline line-through'
}
export interface LogSpan { text: string; style?: LogStyle }
type Mode = 'text' | 'escape' | 'csi' | 'string' | 'stringEscape' | 'intermediate'
interface Rendition { fg?: string; bg?: string; bold?: boolean; italic?: boolean; underline?: boolean; strike?: boolean; inverse?: boolean }
export interface TerminalState { mode: Mode; params: string; stringBell: boolean; style: Rendition }
export const initialTerminalState = (): TerminalState => ({ mode: 'text', params: '', stringBell: false, style: {} })
export const cloneTerminalState = (state: TerminalState): TerminalState => ({ ...state, style: { ...state.style } })
const ESC = '\x1b'
const plainControl = /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/g
const palette = ['#8794a8','#ff737d','#82d9a0','#f0cd72','#83adff','#d49aff','#72d5e8','#e7edf5','#a4b3c7','#ff9ca4','#a3efb4','#ffe29a','#adc9ff','#ebbdff','#a1e8f4','#ffffff']
const rgb = (r: number, g: number, b: number) => 'rgb(' + r + ', ' + g + ', ' + b + ')'
function indexed(n: number): string | undefined {
  if (!Number.isInteger(n) || n < 0 || n > 255) return
  if (n < 16) return palette[n]
  if (n >= 232) return rgb(8 + (n - 232) * 10, 8 + (n - 232) * 10, 8 + (n - 232) * 10)
  const cube = n - 16, level = (x: number) => x ? 55 + x * 40 : 0
  return rgb(level(Math.floor(cube / 36)), level(Math.floor(cube / 6) % 6), level(cube % 6))
}

function sgr(state: TerminalState): void {
  if (!/^[0-9;]*$/.test(state.params) || state.params.length > 96) return
  const codes = state.params.split(';').map(Number)
  let s = state.style
  for (let i = 0; i < codes.length; i++) {
    const n = codes[i]!
    if (n === 0) state.style = s = {}
    else if (n === 1) s.bold = true
    else if (n === 22) delete s.bold
    else if (n === 3) s.italic = true
    else if (n === 23) delete s.italic
    else if (n === 4) s.underline = true
    else if (n === 24) delete s.underline
    else if (n === 7) s.inverse = true
    else if (n === 27) delete s.inverse
    else if (n === 9) s.strike = true
    else if (n === 29) delete s.strike
    else if (n === 39) delete s.fg
    else if (n === 49) delete s.bg
    else if (n >= 30 && n <= 37) s.fg = palette[n - 30]
    else if (n >= 40 && n <= 47) s.bg = palette[n - 40]
    else if (n >= 90 && n <= 97) s.fg = palette[n - 90 + 8]
    else if (n >= 100 && n <= 107) s.bg = palette[n - 100 + 8]
    else if (n === 38 || n === 48) {
      const mode = codes[++i], key = n === 38 ? 'fg' : 'bg'
      if (mode === 5) {
        const color = indexed(codes[++i]!)
        if (color) s[key] = color
      } else if (mode === 2) {
        const components = codes.slice(i + 1, i + 4)
        i += 3
        if (components.length === 3 && components.every(v => Number.isInteger(v) && v >= 0 && v <= 255)) s[key] = rgb(components[0]!, components[1]!, components[2]!)
      } else return
    }
  }
}
function effectiveStyle(s: Rendition): LogStyle | undefined {
  const style: LogStyle = {}
  const fg = s.inverse ? s.bg ?? 'var(--training-log-background)' : s.fg
  const bg = s.inverse ? s.fg ?? 'var(--training-log-foreground)' : s.bg
  if (fg) style.color = fg
  if (bg) style.backgroundColor = bg
  if (s.bold) style.fontWeight = 'bold'
  if (s.italic) style.fontStyle = 'italic'
  if (s.underline || s.strike) style.textDecorationLine = s.underline && s.strike ? 'underline line-through' : s.underline ? 'underline' : 'line-through'
  return Object.keys(style).length ? style : undefined
}

export type TerminalToken =
  | { kind: 'text'; text: string; style?: LogStyle }
  | { kind: 'cr' | 'lf' | 'backspace' }
  | { kind: 'erase'; mode: 0 | 1 | 2 }

// State lives per output stream, survives history/SSE chunk boundaries, and is
// bounded even for a malicious unterminated CSI or OSC/DCS/control string.
export function parseTerminal(text: string, state: TerminalState, emit?: (token: TerminalToken) => void): void {
  let run = '', runStyle: LogStyle | undefined
  const flush = () => {
    if (run) emit?.({ kind: 'text', text: run, style: runStyle })
    run = ''
    runStyle = undefined
  }
  const controlString = (bell: boolean) => { state.mode = 'string'; state.stringBell = bell }
  for (let i = 0; i < text.length; i++) {
    if (state.mode === 'text') {
      // Normal logs contain much more text than control characters. Skip
      // whole runs instead of allocating one intermediate string per code unit.
      plainControl.lastIndex = i
      const next = plainControl.exec(text)?.index ?? text.length
      if (next > i) {
        if (emit) { if (!run) runStyle = effectiveStyle(state.style); run += text.slice(i, next) }
        i = next
        if (i === text.length) break
      }
    }
    const c = text[i]!, n = c.charCodeAt(0)
    switch (state.mode) {
      case 'text':
        if (c === ESC) { flush(); state.mode = 'escape' }
        else if (n === 0x9b) { flush(); state.mode = 'csi'; state.params = '' }
        else if ([0x90,0x98,0x9d,0x9e,0x9f].includes(n)) { flush(); controlString(n === 0x9d) }
        else if (c === '\r' || c === '\n') { flush(); emit?.({ kind: c === '\r' ? 'cr' : 'lf' }) }
        else if (c === '\b') { flush(); emit?.({ kind: 'backspace' }) }
        else if (c === '\t' || (n >= 0x20 && !(n >= 0x7f && n <= 0x9f) && !(n >= 0x202a && n <= 0x202e) && !(n >= 0x2066 && n <= 0x2069))) {
          if (emit) { if (!run) runStyle = effectiveStyle(state.style); run += c }
        }
        break
      case 'escape':
        if (c === '[') { state.mode = 'csi'; state.params = '' }
        else if (c === ']' || c === 'P' || c === 'X' || c === '^' || c === '_') controlString(c === ']')
        else if (c === ESC) state.mode = 'escape'
        else if (n >= 0x20 && n <= 0x2f) state.mode = 'intermediate'
        else state.mode = 'text'
        break
      case 'intermediate':
        if (c === ESC) state.mode = 'escape'
        else if (n >= 0x30 && n <= 0x7e) state.mode = 'text'
        break
      case 'csi':
        if (c === ESC) state.mode = 'escape'
        else if (n >= 0x40 && n <= 0x7e) {
          if (c === 'm') sgr(state)
          else if (c === 'K' && /^(?:[012])?$/.test(state.params)) emit?.({ kind: 'erase', mode: Number(state.params) as 0 | 1 | 2 })
          state.mode = 'text'; state.params = ''
        } else if (state.params.length < 97) state.params += c
        break
      case 'string':
        if (n === 0x9c || (state.stringBell && n === 7)) state.mode = 'text'
        else if (c === ESC) state.mode = 'stringEscape'
        break
      case 'stringEscape':
        if (c === '\\' || n === 0x9c || (state.stringBell && n === 7)) state.mode = 'text'
        else if (c !== ESC) state.mode = 'string'
        break
    }
  }
  flush()
}
