import { describe, expect, it } from 'vitest'
import zhCN from '../../frontend/i18n/zh-CN.json'
import en from '../../frontend/i18n/en.json'

/**
 * 收集嵌套对象的全部叶子键路径（a.b.c 形式），用于对比两种 locale 的键集合。
 */
function collectLeafKeys(obj: Record<string, unknown>, prefix = ''): string[] {
  const keys: string[] = []
  for (const [key, value] of Object.entries(obj)) {
    const path = prefix ? `${prefix}.${key}` : key
    if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
      keys.push(...collectLeafKeys(value as Record<string, unknown>, path))
    } else {
      keys.push(path)
    }
  }
  return keys.sort()
}

describe('training-workspace i18n locale parity', () => {
  it('zh-CN and en expose exactly the same key set', () => {
    const zhKeys = collectLeafKeys(zhCN)
    const enKeys = collectLeafKeys(en)
    expect(enKeys).toEqual(zhKeys)
  })

  it('zh-CN values are non-empty strings', () => {
    for (const key of collectLeafKeys(zhCN)) {
      const parts = key.split('.')
      let cursor: unknown = zhCN
      for (const part of parts) {
        cursor = (cursor as Record<string, unknown>)[part]
      }
      expect(typeof cursor).toBe('string')
      expect((cursor as string).length).toBeGreaterThan(0)
    }
  })

  it('en values are non-empty strings', () => {
    for (const key of collectLeafKeys(en)) {
      const parts = key.split('.')
      let cursor: unknown = en
      for (const part of parts) {
        cursor = (cursor as Record<string, unknown>)[part]
      }
      expect(typeof cursor).toBe('string')
      expect((cursor as string).length).toBeGreaterThan(0)
    }
  })
})
