import { describe, expect, it } from 'vitest'
import { editableCodeText, MAX_EDIT_BYTES, normalizeCodeText, serializeCodeText, mixedCodeEndings } from '@plugin/utils/codeFileEditing.ts'
import { parseCodeFileContent, type CodeFileContent } from '@plugin/composables/codeDeliveryParsers.ts'

function file(content: string, overrides: Partial<CodeFileContent> = {}): CodeFileContent {
  const bytes = new TextEncoder().encode(content)
  return { content: btoa(String.fromCharCode(...bytes)), commit: 'a'.repeat(40), path: 'train.py', kind: 'file', mode: '100644', size_bytes: bytes.length, encoding: 'base64', editable: true, ...overrides }
}

describe('lightweight code file editing', () => {
  it('accepts complete UTF-8 including empty files and executable regular files', () => {
    expect(editableCodeText(file(''))).toBe('')
    expect(editableCodeText(file('print("测试")\n', { mode: '100755' }))).toBe('print("测试")\n')
  })
  it('does not infer editing permission from a successful read', () => {
    expect(editableCodeText(file('ok', { editable: undefined }))).toBeNull()
    expect(editableCodeText(file('ok', { editable: false }))).toBeNull()
    expect(editableCodeText(file('ok', { kind: 'symlink' }))).toBeNull()
    expect(editableCodeText(file('ok', { mode: '120000' }))).toBeNull()
    expect(editableCodeText(file('ok', { mode: '160000' }))).toBeNull()
  })
  it('rejects incomplete bytes, NUL, invalid UTF-8 and git-lfs pointers', () => {
    expect(editableCodeText(file('ok', { size_bytes: MAX_EDIT_BYTES + 1 }))).toBeNull()
    expect(editableCodeText(file('ok', { size_bytes: 3 }))).toBeNull()
    expect(editableCodeText(file('a\0b'))).toBeNull()
    expect(editableCodeText(file('', { size_bytes: 1, content: '/w==' }))).toBeNull()
    expect(editableCodeText(file('version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 1\n'))).toBeNull()
  })
  it('retains BOM and CRLF while normalizing the Monaco input', () => {
    const original = '\uFEFFprint("old")\r\n'
    expect(editableCodeText(file(original))).toBe(original)
    expect(normalizeCodeText(original)).toBe('print("old")\n')
    expect(serializeCodeText(original, 'print("new")\n')).toBe('\uFEFFprint("new")\r\n')
    expect(serializeCodeText('a\rb\r', 'c\nd\n')).toBe('c\rd\r')
    expect(mixedCodeEndings('a\r\nb\n')).toBe(true)
  })
  it('parses explicit editable metadata and accepts legacy read-only payloads', () => {
    expect(parseCodeFileContent(file('')).editable).toBe(true)
    const { editable, mode, kind, ...legacy } = file('read only')
    expect(editableCodeText(parseCodeFileContent(legacy))).toBeNull()
  })
})
