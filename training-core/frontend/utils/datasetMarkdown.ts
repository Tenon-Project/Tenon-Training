export interface MarkdownInlineToken {
  type: 'text' | 'strong' | 'em' | 'strike' | 'code' | 'link'
  text: string
  href?: string
}

export interface MarkdownListItem {
  tokens: MarkdownInlineToken[]
  checked: boolean | null
}

export type MarkdownBlock =
  | { type: 'heading'; level: number; tokens: MarkdownInlineToken[] }
  | { type: 'paragraph'; tokens: MarkdownInlineToken[] }
  | { type: 'blockquote'; lines: MarkdownInlineToken[][] }
  | { type: 'code'; lang: string; content: string }
  | { type: 'list'; ordered: boolean; items: MarkdownListItem[] }
  | { type: 'table'; headers: MarkdownInlineToken[][]; rows: MarkdownInlineToken[][][] }
  | { type: 'hr' }

export interface DatasetCardMetadataEntry {
  key: string
  values: string[]
}

export interface ParsedDatasetMarkdown {
  metadata: DatasetCardMetadataEntry[]
  blocks: MarkdownBlock[]
}

const UNSAFE_SCHEME_PATTERN = /^\s*(?:javascript|vbscript|data):/i

/** 仅允许安全链接目标（relative / hash / http(s)），拒绝危险协议。 */
export function isSafeMarkdownHref(rawHref: string): boolean {
  const href = String(rawHref || '').trim()
  if (!href || UNSAFE_SCHEME_PATTERN.test(href)) return false
  if (href.startsWith('#') || href.startsWith('/') || href.startsWith('./') || href.startsWith('../')) return true
  if (!href.includes(':')) return true
  return /^https?:\/\//i.test(href)
}

function unquoteScalar(raw: string): string {
  const trimmed = raw.trim()
  if (
    (trimmed.startsWith('"') && trimmed.endsWith('"') && trimmed.length >= 2)
    || (trimmed.startsWith("'") && trimmed.endsWith("'") && trimmed.length >= 2)
  ) {
    return trimmed.slice(1, -1)
  }
  return trimmed
}

function extractFrontmatter(source: string): { metadata: DatasetCardMetadataEntry[]; body: string } {
  const normalized = source.replace(/\r\n?/g, '\n')
  if (!normalized.startsWith('---\n')) {
    return { metadata: [], body: normalized }
  }
  const endMarker = normalized.indexOf('\n---', 4)
  if (endMarker < 0) {
    return { metadata: [], body: normalized }
  }
  const closingLineEnd = normalized.indexOf('\n', endMarker + 4)
  const rawYaml = normalized.slice(4, endMarker)
  const body = closingLineEnd >= 0 ? normalized.slice(closingLineEnd + 1) : ''

  const entries: DatasetCardMetadataEntry[] = []
  let currentEntry: DatasetCardMetadataEntry | null = null

  for (const line of rawYaml.split('\n')) {
    if (!line.trim() || line.trim().startsWith('#')) continue
    const listMatch = /^\s+-\s+(.*)$/.exec(line)
    if (listMatch && currentEntry) {
      const value = unquoteScalar(listMatch[1])
      if (value) currentEntry.values.push(value)
      continue
    }
    const kvMatch = /^([A-Za-z0-9_.-]+):\s*(.*)$/.exec(line)
    if (!kvMatch) continue
    const key = kvMatch[1].trim()
    const rest = kvMatch[2].trim()
    if (!rest) {
      currentEntry = { key, values: [] }
      entries.push(currentEntry)
      continue
    }
    if (rest.startsWith('[') && rest.endsWith(']')) {
      const inner = rest.slice(1, -1).split(',').map(unquoteScalar).filter(Boolean)
      currentEntry = { key, values: inner }
      entries.push(currentEntry)
      continue
    }
    currentEntry = { key, values: [unquoteScalar(rest)] }
    entries.push(currentEntry)
  }

  return {
    metadata: entries.filter(item => item.values.length > 0),
    body,
  }
}

export function parseInlineMarkdown(input: string): MarkdownInlineToken[] {
  const tokens: MarkdownInlineToken[] = []
  let cursor = 0

  const pushText = (chunk: string) => {
    if (!chunk) return
    const last = tokens.at(-1)
    if (last && last.type === 'text') {
      last.text += chunk
    } else {
      tokens.push({ type: 'text', text: chunk })
    }
  }

  while (cursor < input.length) {
    if (input[cursor] === '\\' && cursor + 1 < input.length) {
      pushText(input[cursor + 1])
      cursor += 2
      continue
    }

    if (input[cursor] === '`') {
      const end = input.indexOf('`', cursor + 1)
      if (end > cursor + 1) {
        tokens.push({ type: 'code', text: input.slice(cursor + 1, end) })
        cursor = end + 1
        continue
      }
    }

    if (input[cursor] === '[') {
      const closeBracket = input.indexOf(']', cursor + 1)
      if (closeBracket > cursor && input[closeBracket + 1] === '(') {
        let depth = 1
        let scan = closeBracket + 2
        while (scan < input.length && depth > 0) {
          if (input[scan] === '(') depth += 1
          else if (input[scan] === ')') depth -= 1
          if (depth > 0) scan += 1
        }
        const closeParen = depth === 0 ? scan : -1
        if (closeParen > closeBracket + 1) {
          const label = input.slice(cursor + 1, closeBracket)
          const href = input.slice(closeBracket + 2, closeParen).trim()
          if (isSafeMarkdownHref(href)) {
            tokens.push({ type: 'link', text: label || href, href })
          } else {
            pushText(label || href)
          }
          cursor = closeParen + 1
          continue
        }
      }
    }

    if (input.startsWith('**', cursor) || input.startsWith('__', cursor)) {
      const marker = input.slice(cursor, cursor + 2)
      const end = input.indexOf(marker, cursor + 2)
      if (end > cursor + 2) {
        tokens.push({ type: 'strong', text: input.slice(cursor + 2, end) })
        cursor = end + 2
        continue
      }
    }

    if (input.startsWith('~~', cursor)) {
      const end = input.indexOf('~~', cursor + 2)
      if (end > cursor + 2) {
        tokens.push({ type: 'strike', text: input.slice(cursor + 2, end) })
        cursor = end + 2
        continue
      }
    }

    if (input[cursor] === '*' || input[cursor] === '_') {
      const marker = input[cursor]
      const end = input.indexOf(marker, cursor + 1)
      if (end > cursor + 1 && !/\s/.test(input[cursor + 1])) {
        tokens.push({ type: 'em', text: input.slice(cursor + 1, end) })
        cursor = end + 1
        continue
      }
    }

    pushText(input[cursor])
    cursor += 1
  }

  return tokens
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '')
  return trimmed.split('|').map(cell => cell.trim())
}

function isTableDivider(line: string): boolean {
  const trimmed = line.trim()
  if (!trimmed.includes('|') || !trimmed.includes('-')) return false
  const cells = splitTableRow(trimmed)
  return cells.length > 0 && cells.every(cell => /^:?-{3,}:?$/.test(cell))
}

function isHorizontalRule(line: string): boolean {
  return /^(?:-\s*){3,}$|^(?:\*\s*){3,}$|^(?:_\s*){3,}$/.test(line.trim())
}

/** 将 Dataset Card / README Markdown 解析为安全的声明式块结构。 */
export function parseDatasetMarkdown(source: string): ParsedDatasetMarkdown {
  const { metadata, body } = extractFrontmatter(source || '')
  const lines = body.split('\n')
  const blocks: MarkdownBlock[] = []
  let index = 0

  while (index < lines.length) {
    const line = lines[index]
    const trimmed = line.trim()

    if (!trimmed) {
      index += 1
      continue
    }

    if (trimmed.startsWith('```')) {
      const lang = trimmed.slice(3).trim()
      const codeLines: string[] = []
      index += 1
      while (index < lines.length && !lines[index].trim().startsWith('```')) {
        codeLines.push(lines[index])
        index += 1
      }
      if (index < lines.length) index += 1
      blocks.push({ type: 'code', lang, content: codeLines.join('\n') })
      continue
    }

    const headingMatch = /^(#{1,6})\s+(.*)$/.exec(trimmed)
    if (headingMatch) {
      blocks.push({
        type: 'heading',
        level: headingMatch[1].length,
        tokens: parseInlineMarkdown(headingMatch[2].replace(/\s+#+\s*$/, '')),
      })
      index += 1
      continue
    }

    if (isHorizontalRule(line)) {
      blocks.push({ type: 'hr' })
      index += 1
      continue
    }

    if (trimmed.startsWith('>')) {
      const quoteLines: MarkdownInlineToken[][] = []
      while (index < lines.length && lines[index].trim().startsWith('>')) {
        const text = lines[index].trim().replace(/^>\s?/, '')
        quoteLines.push(parseInlineMarkdown(text))
        index += 1
      }
      blocks.push({ type: 'blockquote', lines: quoteLines })
      continue
    }

    if (trimmed.includes('|') && index + 1 < lines.length && isTableDivider(lines[index + 1])) {
      const headerCells = splitTableRow(line).map(parseInlineMarkdown)
      const colCount = headerCells.length
      index += 2
      const bodyRows: MarkdownInlineToken[][][] = []
      while (index < lines.length) {
        const rowLine = lines[index].trim()
        if (!rowLine || !rowLine.includes('|')) break
        const parsedRow = splitTableRow(rowLine).slice(0, colCount).map(parseInlineMarkdown)
        while (parsedRow.length < colCount) parsedRow.push([])
        bodyRows.push(parsedRow)
        index += 1
      }
      blocks.push({ type: 'table', headers: headerCells, rows: bodyRows })
      continue
    }

    const ulMatch = /^\s*[-*+]\s+(.*)$/.exec(line)
    const olMatch = /^\s*\d+[.)]\s+(.*)$/.exec(line)
    if (ulMatch || olMatch) {
      const ordered = Boolean(olMatch)
      const items: MarkdownListItem[] = []
      while (index < lines.length) {
        const current = lines[index]
        const match = ordered
          ? /^\s*\d+[.)]\s+(.*)$/.exec(current)
          : /^\s*[-*+]\s+(.*)$/.exec(current)
        if (!match) break
        let text = match[1]
        let checked: boolean | null = null
        if (!ordered) {
          const taskMatch = /^\[( |x|X)\]\s+(.*)$/.exec(text)
          if (taskMatch) {
            checked = taskMatch[1].toLowerCase() === 'x'
            text = taskMatch[2]
          }
        }
        items.push({ tokens: parseInlineMarkdown(text), checked })
        index += 1
      }
      blocks.push({ type: 'list', ordered, items })
      continue
    }

    const paragraphLines: string[] = []
    while (index < lines.length) {
      const current = lines[index]
      const currentTrimmed = current.trim()
      if (
        !currentTrimmed
        || currentTrimmed.startsWith('```')
        || currentTrimmed.startsWith('>')
        || /^(#{1,6})\s+/.test(currentTrimmed)
        || isHorizontalRule(current)
        || /^\s*[-*+]\s+/.test(current)
        || /^\s*\d+[.)]\s+/.test(current)
        || (currentTrimmed.includes('|') && index + 1 < lines.length && isTableDivider(lines[index + 1]))
      ) {
        break
      }
      paragraphLines.push(currentTrimmed)
      index += 1
    }
    if (paragraphLines.length) {
      blocks.push({ type: 'paragraph', tokens: parseInlineMarkdown(paragraphLines.join(' ')) })
    } else {
      index += 1
    }
  }

  return { metadata, blocks }
}
