import { describe, expect, it } from 'vitest'
import { isSafeMarkdownHref, parseDatasetMarkdown, parseInlineMarkdown } from '../../../frontend/utils/datasetMarkdown.ts'
import { detectTabularKind, parseDatasetTabularPreview } from '../../../frontend/utils/datasetTabular.ts'
import { findReadmeEntry, presentDatasetFile } from '../../../frontend/utils/datasetFileIcons.ts'

describe('Dataset Markdown & Frontmatter parser', () => {
  it('extracts Hugging Face YAML frontmatter tags and renders headings/lists/tables/code', () => {
    const source = [
      '---',
      'license: apache-2.0',
      'language:',
      '  - en',
      '  - zh',
      'tags: [vision, detection]',
      '# ignored comment',
      '---',
      '# Animals Dataset',
      '',
      'Includes **annotated** samples and [docs](https://example.com/docs).',
      '',
      '- [x] Verified split',
      '- [ ] Pending validation',
      '',
      '| Split | Count |',
      '| --- | --- |',
      '| train | 1200 |',
      '| val | 300 |',
      '',
      '```python',
      'print("hello")',
      '```',
    ].join('\n')

    const parsed = parseDatasetMarkdown(source)
    expect(parsed.metadata).toEqual([
      { key: 'license', values: ['apache-2.0'] },
      { key: 'language', values: ['en', 'zh'] },
      { key: 'tags', values: ['vision', 'detection'] },
    ])

    expect(parsed.blocks.map(block => block.type)).toEqual(['heading', 'paragraph', 'list', 'table', 'code'])
    const heading = parsed.blocks[0]
    expect(heading.type === 'heading' ? heading.level : 0).toBe(1)

    const list = parsed.blocks[2]
    expect(list.type === 'list' ? list.items.map(i => i.checked) : []).toEqual([true, false])

    const table = parsed.blocks[3]
    expect(table.type === 'table' ? table.rows.length : 0).toBe(2)

    const code = parsed.blocks[4]
    expect(code.type === 'code' ? code.lang : '').toBe('python')
    expect(code.type === 'code' ? code.content : '').toBe('print("hello")')
  })

  it('rejects javascript/vbscript/data links while preserving safe URLs', () => {
    expect(isSafeMarkdownHref('https://huggingface.co/datasets')).toBe(true)
    expect(isSafeMarkdownHref('./data/train.csv')).toBe(true)
    expect(isSafeMarkdownHref('#section')).toBe(true)
    expect(isSafeMarkdownHref('  javascript:alert(1)')).toBe(false)
    expect(isSafeMarkdownHref('DATA:text/html,<script>alert(1)</script>')).toBe(false)
    expect(isSafeMarkdownHref('vbscript:msgbox(1)')).toBe(false)

    const tokens = parseInlineMarkdown('[click](javascript:alert(1)) and [ok](https://example.org)')
    expect(tokens.filter(tok => tok.type === 'link')).toEqual([
      { type: 'link', text: 'ok', href: 'https://example.org' },
    ])
    expect(tokens[0]).toEqual({ type: 'text', text: 'click and ' })
  })
})

describe('Dataset Tabular Preview parser (CSV/TSV/JSONL)', () => {
  it('detects tabular formats from path and mime type', () => {
    expect(detectTabularKind('data/train.csv', '')).toBe('csv')
    expect(detectTabularKind('eval.tsv', '')).toBe('tsv')
    expect(detectTabularKind('records.jsonl', '')).toBe('jsonl')
    expect(detectTabularKind('stream', 'application/x-ndjson')).toBe('jsonl')
    expect(detectTabularKind('README.md', 'text/markdown')).toBeNull()
  })

  it('parses RFC-4180 CSV with quoted commas and escaped quotes', () => {
    const csv = 'id,label,caption\n1,"cat, small","a ""cute"" cat"\n2,dog,running\n'
    const preview = parseDatasetTabularPreview(csv, 'csv')
    expect(preview).toEqual({
      kind: 'csv',
      headers: ['id', 'label', 'caption'],
      rows: [
        ['1', 'cat, small', 'a "cute" cat'],
        ['2', 'dog', 'running'],
      ],
      totalRows: 2,
      truncatedRows: false,
      truncatedCols: false,
    })
  })

  it('parses JSONL records and flags truncation bounds safely', () => {
    const lines = Array.from({ length: 5 }, (_, idx) => JSON.stringify({ id: idx, meta: { ok: true }, extra: idx }))
    const preview = parseDatasetTabularPreview(lines.join('\n'), 'jsonl', 3, 2)
    expect(preview).toEqual({
      kind: 'jsonl',
      headers: ['id', 'meta'],
      rows: [
        ['0', '{"ok":true}'],
        ['1', '{"ok":true}'],
        ['2', '{"ok":true}'],
      ],
      totalRows: 3,
      truncatedRows: true,
      truncatedCols: true,
    })
  })

  it('returns null for malformed JSONL or empty content', () => {
    expect(parseDatasetTabularPreview('', 'csv')).toBeNull()
    expect(parseDatasetTabularPreview('not-json\n{"a":1}', 'jsonl')).toBeNull()
  })
})

describe('Dataset file icons and README matching', () => {
  it('picks README priority per folder without matching sibling subdirectories', () => {
    const files = [
      { path: 'train/', type: 'dir' },
      { path: 'train/readme.md', type: 'file' },
      { path: 'README.txt', type: 'file' },
      { path: 'README.md', type: 'file' },
    ]
    expect(findReadmeEntry(files, '')?.path).toBe('README.md')
    expect(findReadmeEntry(files, 'train/')?.path).toBe('train/readme.md')
    expect(findReadmeEntry(files, 'empty/')).toBeNull()

    expect(presentDatasetFile('train.jsonl')).toEqual({
      icon: 'mdi-code-json',
      color: 'warning',
      formatLabel: 'JSONL',
    })
  })
})
