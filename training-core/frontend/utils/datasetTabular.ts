export type TabularKind = 'csv' | 'tsv' | 'jsonl'

export interface DatasetTabularPreview {
  kind: TabularKind
  headers: string[]
  rows: string[][]
  totalRows: number
  truncatedRows: boolean
  truncatedCols: boolean
}

export function detectTabularKind(filePath: string, mimeType: string): TabularKind | null {
  const lower = String(filePath || '').toLowerCase()
  const mime = String(mimeType || '').toLowerCase()
  if (lower.endsWith('.tsv') || mime === 'text/tab-separated-values') return 'tsv'
  if (lower.endsWith('.csv') || mime === 'text/csv') return 'csv'
  if (lower.endsWith('.jsonl') || lower.endsWith('.ndjson') || mime === 'application/x-ndjson') return 'jsonl'
  return null
}

function parseDelimitedRecords(source: string, delimiter: string, maxRows: number): { records: string[][]; truncatedRows: boolean } {
  const records: string[][] = []
  let row: string[] = []
  let field = ''
  let inQuotes = false
  let truncatedRows = false
  const text = source.replace(/\r\n?/g, '\n')

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"'
          i += 1
        } else {
          inQuotes = false
        }
      } else {
        field += ch
      }
      continue
    }

    if (ch === '"' && !field) {
      inQuotes = true
      continue
    }
    if (ch === delimiter) {
      row.push(field)
      field = ''
      continue
    }
    if (ch === '\n') {
      row.push(field)
      field = ''
      if (row.some(cell => cell !== '')) {
        if (records.length < maxRows + 1) {
          records.push(row)
        } else {
          truncatedRows = true
          break
        }
      }
      row = []
      continue
    }
    field += ch
  }

  if (!truncatedRows && (field !== '' || row.length > 0)) {
    row.push(field)
    if (row.some(cell => cell !== '')) {
      if (records.length < maxRows + 1) {
        records.push(row)
      } else {
        truncatedRows = true
      }
    }
  }

  return { records, truncatedRows }
}

function stringifyCell(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

function parseJsonlPreview(source: string, maxRows: number, maxCols: number): DatasetTabularPreview | null {
  const lines = source.split(/\r?\n/).filter(line => line.trim().length > 0)
  if (!lines.length) return null

  const objects: Array<Record<string, unknown>> = []
  const keyOrder: string[] = []
  let truncatedRows = false
  let truncatedCols = false

  for (const line of lines) {
    if (objects.length >= maxRows) {
      truncatedRows = true
      break
    }
    try {
      const parsed: unknown = JSON.parse(line)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null
      const record = parsed as Record<string, unknown>
      for (const key of Object.keys(record)) {
        if (!keyOrder.includes(key)) {
          if (keyOrder.length < maxCols) keyOrder.push(key)
          else truncatedCols = true
        }
      }
      objects.push(record)
    } catch {
      return null
    }
  }

  if (!objects.length || !keyOrder.length) return null
  const rows = objects.map(record => keyOrder.map(key => stringifyCell(record[key])))
  return {
    kind: 'jsonl',
    headers: keyOrder,
    rows,
    totalRows: rows.length,
    truncatedRows,
    truncatedCols,
  }
}

/** 将 CSV / TSV / JSONL 前若干行解析为数据集表格预览，超过阈值安全截断。 */
export function parseDatasetTabularPreview(
  source: string,
  kind: TabularKind,
  maxRows = 50,
  maxCols = 16,
): DatasetTabularPreview | null {
  if (!source || !source.trim()) return null
  if (kind === 'jsonl') {
    return parseJsonlPreview(source, maxRows, maxCols)
  }
  const delimiter = kind === 'tsv' ? '\t' : ','
  const { records, truncatedRows } = parseDelimitedRecords(source, delimiter, maxRows)
  if (!records.length) return null

  const rawHeaders = records[0]
  const rawBody = records.slice(1)
  const truncatedCols = rawHeaders.length > maxCols || rawBody.some(r => r.length > maxCols)
  const colCount = Math.min(maxCols, Math.max(rawHeaders.length, ...rawBody.map(r => r.length), 0))
  if (colCount === 0) return null

  const headers = Array.from({ length: colCount }, (_, index) => rawHeaders[index] || `col_${index + 1}`)
  const rows = rawBody.slice(0, maxRows).map(record =>
    Array.from({ length: colCount }, (_, index) => record[index] ?? ''),
  )
  return {
    kind,
    headers,
    rows,
    totalRows: rows.length,
    truncatedRows,
    truncatedCols,
  }
}
