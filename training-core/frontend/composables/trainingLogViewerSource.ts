import { segmentLogLine, type Coverage, type HistoryStatus, type LogLine, type LogPage, type TextStyleSpan } from '@tenon/plugin-ui'
import type { JobLogLine } from './jobLogBuffer.ts'

export function logCoverage(value: unknown): Coverage {
  return value === 'pending_only' || value === 'partial' ? value : value === 'complete' ? 'complete' : 'partial'
}
export function logHistory(value: unknown): HistoryStatus {
  return value === 'full' || value === 'excerpt' || value === 'uncollected' || value === 'unmigrated' || value === 'incomplete' ? value : 'unknown'
}

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid log page')
  return value as Record<string, unknown>
}
function offset(value: unknown): string {
  if (typeof value !== 'string' || !/^(0|[1-9][0-9]*)$/.test(value)) throw new Error('Invalid log offset')
  return value
}
function color(value: unknown): string | undefined {
  return typeof value === 'string' && /^#[0-9a-f]{6}$/i.test(value) ? value : undefined
}
function safeStyles(value: unknown, text: string): TextStyleSpan[] {
  if (!Array.isArray(value)) return []
  const out: TextStyleSpan[] = []
  let last = 0
  for (const raw of value.slice(0, 256)) {
    const row = object(raw)
    const start = row.start, end = row.end
    if (typeof start !== 'number' || !Number.isInteger(start) || typeof end !== 'number' || !Number.isInteger(end) || start < last || end <= start || end > text.length) throw new Error('Invalid log style')
    last = end
    out.push({ start, end, fg: color(row.fg), bg: color(row.bg), bold: row.bold === true, italic: row.italic === true, underline: row.underline === true, strike: row.strike === true })
  }
  return out
}
export function parseBusinessLogPage(value: unknown): LogPage {
  const page = object(value)
  if (!Array.isArray(page.items) || typeof page.backend_epoch !== 'string' || typeof page.as_of !== 'string' || (page.next_cursor !== null && page.next_cursor !== undefined && typeof page.next_cursor !== 'string')) throw new Error('Invalid business log page')
  const items = page.items.map(raw => {
    const row = object(raw)
    const { execution_id, stream, text, refresh_index } = row
    if (typeof execution_id !== 'string' || !execution_id || (stream !== 'stdout' && stream !== 'stderr') || typeof text !== 'string' || typeof refresh_index !== 'number' || !Number.isSafeInteger(refresh_index) || refresh_index < 0) throw new Error('Invalid log line')
    const lineStart = offset(row.line_start)
    const segmentStart = row.segment_start === undefined ? lineStart : offset(row.segment_start)
    const result: LogLine = { key: JSON.stringify([execution_id, stream, lineStart, refresh_index, segmentStart]), executionId: execution_id, stream, text, refreshIndex: refresh_index, seqStart: offset(row.seq_start), seqEnd: offset(row.seq_end), lineStart, segmentStart, continued: row.continued === true, kind: row.kind === 'gap' || row.kind === 'stage' ? row.kind : 'text', styles: safeStyles(row.styles, text) }
    if (typeof row.group_key === 'string') result.groupKey = row.group_key
    if (typeof row.time === 'string') result.time = row.time
    if (typeof row.match_start === 'string' && typeof row.match_end === 'string') {
      const ranges: [number, number][] = []
      if (Array.isArray(row.display_ranges)) for (const range of row.display_ranges) {
        if (Array.isArray(range) && range.length === 2 && Number.isInteger(range[0]) && Number.isInteger(range[1]) && range[0] >= 0 && range[1] > range[0] && range[1] <= text.length) ranges.push([range[0], range[1]])
      }
      result.match = { start: offset(row.match_start), end: offset(row.match_end), displayRanges: ranges }
      result.key = JSON.stringify([execution_id, stream, lineStart, refresh_index, segmentStart, result.match.start])
    }
    return result
  })
  return { items, nextCursor: typeof page.next_cursor === 'string' ? page.next_cursor : null, coverage: logCoverage(page.coverage), history: logHistory(page.history_status), epoch: page.backend_epoch, asOf: page.as_of }
}

const currentRows = new WeakMap<JobLogLine, { resource: string; text: string; spans: JobLogLine['spans']; executionId?: string; lines: LogLine[] }>()

/** Display-only identities from the existing sequence/line buffer. They never travel to the context API. */
export function currentLogLines(records: readonly JobLogLine[], resource: string, stream?: string, execution?: string): LogLine[] {
  return records.flatMap((row, index) => {
    const output = row.stream || 'stdout'
    if ((stream && stream !== output) || (execution && execution !== row.executionId)) return []
    const key = row.key || `local:${index}`
    const cached = row.key ? currentRows.get(row) : undefined
    if (cached && cached.resource === resource && cached.text === row.text && cached.spans === row.spans && cached.executionId === row.executionId) return cached.lines
    const [seq, line] = key.split(':')
    const seqStart = seq && /^\d+$/.test(seq) ? seq : String(index)
    const lineStart = line && /^\d+$/.test(line) ? line : String(index)
    const styles: TextStyleSpan[] = []
    let start = 0
    for (const span of row.spans || []) {
      const end = start + span.text.length
      const style = span.style
      if (style) styles.push({ start, end, fg: style.color, bg: style.backgroundColor, bold: style.fontWeight === 'bold', italic: style.fontStyle === 'italic', underline: style.textDecorationLine?.includes('underline'), strike: style.textDecorationLine?.includes('line-through') })
      start = end
    }
    const segments = segmentLogLine({ key: JSON.stringify([resource, output, key]), executionId: row.executionId || resource, stream: output, lineStart, segmentStart: lineStart, refreshIndex: 0, seqStart, seqEnd: seqStart, text: row.text, kind: row.gapSize !== undefined ? 'gap' as const : row.preparation ? 'stage' as const : 'text' as const, styles })
    if (row.key) currentRows.set(row,{resource,text:row.text,spans:row.spans,executionId:row.executionId,lines:segments})
    return segments
  })
}
