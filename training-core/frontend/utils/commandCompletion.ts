import { DATASET_PLACEHOLDER_PREFIX } from './datasetPlaceholder.ts'

/** UTF-16 indices match the native textarea selection and slice APIs. */
export interface CommandCompletionRange {
  start: number
  end: number
  query: string
}

/** Replace only this line's active literal; never capture a previous argument or line. */
export function commandCompletionRange(value: string, cursor: number): CommandCompletionRange | null {
  if (!Number.isInteger(cursor) || cursor < 0 || cursor > value.length) return null
  const lineStart = value.lastIndexOf('\n', cursor - 1) + 1
  const prefix = DATASET_PLACEHOLDER_PREFIX
  const start = value.lastIndexOf(prefix, cursor - prefix.length)
  if (start < lineStart || start + prefix.length > cursor) return null
  const query = value.slice(start + prefix.length, cursor)
  if (!/^[A-Za-z0-9%._~:-]*$/.test(query)) return null
  const suffix = /^[A-Za-z0-9%._~:-]*\}/.exec(value.slice(cursor))?.[0] || ''
  return { start, end: cursor + suffix.length, query }
}

export function normalizedCommandLength(value: string): number {
  return value.replace(/\\\r?\n\s*/g, ' ').replace(/[\r\n]+/g, ' ').replace(/\s+/g, ' ').trim().length
}

export function canInsertCommandLiteral(value: string, start: number, end: number, literal: string): boolean {
  return Number.isInteger(start) && Number.isInteger(end) && start >= 0 && end >= start && end <= value.length
    && normalizedCommandLength(value.slice(0, start) + literal + value.slice(end)) <= 500
}
