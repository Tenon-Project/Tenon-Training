import { describe, expect, it } from 'vitest'
import zh from '../../../../frontend/i18n/zh-CN.json'
import en from '../../../../frontend/i18n/en.json'

function leaves(value: unknown, prefix = ''): Array<[string, unknown]> {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return Object.entries(value).flatMap(([key, child]) => leaves(child, prefix ? `${prefix}.${key}` : key))
  }
  return [[prefix, value]]
}

describe('training-core merged locale contract (调度器并入后全量字典)', () => {
  it('keeps identical keys and placeholder sets in Chinese and English', () => {
    const chinese = new Map(leaves(zh))
    const english = new Map(leaves(en))
    expect([...chinese.keys()].sort()).toEqual([...english.keys()].sort())
    for (const [key, value] of chinese) {
      const other = english.get(key)
      expect(typeof value, key).toBe('string')
      expect(typeof other, key).toBe('string')
      if (typeof value !== 'string' || typeof other !== 'string') continue
      const placeholders = (text: string) => [...text.matchAll(/\{([a-zA-Z0-9_]+)\}/g)].map(match => match[1]).sort()
      expect(placeholders(value), key).toEqual(placeholders(other))
    }
  })
  it('has no empty translation values', () => {
    for (const dictionary of [zh, en]) {
      expect(leaves(dictionary).filter(([, value]) => typeof value !== 'string' || !value.trim())).toEqual([])
    }
  })
})
