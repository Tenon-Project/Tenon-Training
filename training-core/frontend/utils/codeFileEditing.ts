import type { CodeFileContent } from '../composables/codeDeliveryParsers.ts'
import { decodeBase64Bytes } from './codeSyntaxHighlight.ts'

export const MAX_EDIT_BYTES = 512 * 1024

export function editableCodeText(file: CodeFileContent | null): string | null {
  if (!file || file.editable !== true || file.kind !== 'file' || !['100644', '100755'].includes(file.mode || '')
    || !Number.isInteger(file.size_bytes) || file.size_bytes < 0 || file.size_bytes > MAX_EDIT_BYTES) return null
  const bytes = decodeBase64Bytes(file.content)
  if (!bytes || bytes.length !== file.size_bytes || bytes.includes(0)) return null
  try {
    // Preserve UTF-8 BOM as part of the exact original bytes.
    const original = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
    if (original.startsWith('version https://git-lfs.github.com/spec/v1\n')) return null
    return original
  } catch { return null }
}

export function normalizeCodeText(original: string): string {
  return original.replace(/^\uFEFF/, '').replace(/\r\n|\r/g, '\n')
}

export function mixedCodeEndings(original: string): boolean {
  const remaining = original.replace(/\r\n/g, '')
  return [original.includes('\r\n'), remaining.includes('\n'), remaining.includes('\r')].filter(Boolean).length > 1
}

export function serializeCodeText(original: string, draft: string): string {
  const remaining = original.replace(/\r\n/g, '')
  let content = normalizeCodeText(draft)
  if (original.includes('\r\n') && !remaining.includes('\n') && !remaining.includes('\r')) content = content.replace(/\n/g, '\r\n')
  else if (!original.includes('\n') && original.includes('\r')) content = content.replace(/\n/g, '\r')
  return original.startsWith('\uFEFF') ? '\uFEFF' + content : content
}
