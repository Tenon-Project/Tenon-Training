/** A bounded, literal reference to a user-selected, project-visible dataset version. */
export interface DatasetPlaceholder {
  id: string
  label: string
  token: string
}
const prefix = '{dataset:'
export const DATASET_PLACEHOLDER_PREFIX = prefix
const canonicalId = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const encodedLabel = /^(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+$/

function encodeVersion(label: string): string {
  return encodeURIComponent(label).replace(/[!'()*]/g, char => '%' + char.charCodeAt(0).toString(16).toUpperCase())
}

export function datasetPlaceholder(id: string, datasetId: string, name: string, version: string): DatasetPlaceholder | null {
  const compact = datasetId.toLowerCase().replace(/-/g, '')
  if (!/^[0-9a-f]{32}$/.test(compact) || !id || !version) return null
  // Reject malformed input instead of deriving a label from an ID or metadata.
  if (!canonicalId.test(datasetId.toLowerCase()) && !/^[0-9a-f]{32}$/.test(datasetId.toLowerCase())) return null
  const canonical = [compact.slice(0, 8), compact.slice(8, 12), compact.slice(12, 16), compact.slice(16, 20), compact.slice(20)].join('-')
  try {
    return { id, label: `${name}:${version}`, token: `${prefix}${canonical}:${encodeVersion(version)}}` }
  } catch { return null }
}

export type DatasetPlaceholderIssue = 'malformed' | 'unselected'
function canonicalToken(token: string): string | null {
  const body = token.slice(prefix.length, -1)
  const separator = body.indexOf(':')
  if (separator < 0) return null
  const dataset = body.slice(0, separator)
  const version = body.slice(separator + 1)
  if (!canonicalId.test(dataset) || !encodedLabel.test(version)) return null
  try {
    const canonical = encodeVersion(decodeURIComponent(version))
    if (canonical !== version.replace(/%[0-9a-f]{2}/gi, match => match.toUpperCase())) return null
    return `${prefix}${dataset}:${canonical}}`
  } catch { return null }
}

/** Only reserved dataset prefixes are interpreted. Old commands and other braces are untouched. */
export function datasetPlaceholderIssue(command: string, selected: readonly DatasetPlaceholder[]): DatasetPlaceholderIssue | null {
  const tokens = new Set(selected.map(reference => reference.token))
  let offset = 0
  let unselected = false
  while (true) {
    const start = command.indexOf(prefix, offset)
    if (start < 0) return unselected ? 'unselected' : null
    const close = command.indexOf('}', start + prefix.length)
    if (close < 0) return 'malformed'
    const token = canonicalToken(command.slice(start, close + 1))
    if (!token) return 'malformed'
    if (!tokens.has(token)) unselected = true
    offset = close + 1
  }
}
