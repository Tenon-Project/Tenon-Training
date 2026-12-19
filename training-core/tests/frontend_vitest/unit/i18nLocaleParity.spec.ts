import { frontendPath } from '@plugin-test-paths'
import { describe, expect, it } from 'vitest'
import fs from 'node:fs/promises'
import path from 'node:path'

const i18nRoot = frontendPath(__dirname, 'i18n')
const LOCALES = ['zh-CN.json', 'en.json', 'en-US.json'] as const

type LocaleDict = Record<string, unknown>

async function loadLocale(file: string): Promise<LocaleDict> {
  const raw = await fs.readFile(path.join(i18nRoot, file), 'utf8')
  return JSON.parse(raw) as LocaleDict
}

function flattenKeys(value: unknown, prefix = ''): string[] {
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    return Object.entries(value as LocaleDict).flatMap(([key, child]) =>
      flattenKeys(child, prefix ? `${prefix}.${key}` : key),
    )
  }
  return [prefix]
}

function leafEntries(value: unknown, prefix = ''): Array<[string, unknown]> {
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    return Object.entries(value as LocaleDict).flatMap(([key, child]) =>
      leafEntries(child, prefix ? `${prefix}.${key}` : key),
    )
  }
  return [[prefix, value]]
}

function placeholders(text: string): string[] {
  return [...text.matchAll(/\{([a-zA-Z0-9_]+)\}/g)].map((m) => m[1]).sort()
}

const locales = Object.fromEntries(
  LOCALES.map((file) => [file, {} as LocaleDict]),
) as Record<(typeof LOCALES)[number], LocaleDict>

describe('training-core i18n locale parity', () => {
  it('resolves all literal frontend translation references in every locale', async () => {
    const frontendRoot = path.resolve(i18nRoot, '..')
    const files = (await fs.readdir(frontendRoot, { recursive: true })).filter(file => /\.(vue|ts)$/.test(file))
    const referenced = new Set<string>()
    const dynamicPrefixes = new Set<string>()
    for (const file of files) {
      const source = await fs.readFile(path.join(frontendRoot, file), 'utf8')
      for (const match of source.matchAll(/\bt\('([^']+)'/g)) referenced.add(match[1])
      for (const match of source.matchAll(/\bt\(\s*`([A-Za-z0-9_.]+)\$\{/g)) dynamicPrefixes.add(match[1])
    }
    for (const file of LOCALES) {
      const keys = new Set(flattenKeys(await loadLocale(file)))
      expect([...referenced].filter(key => !keys.has(key)), `${file} missing referenced keys`).toEqual([])
      expect([...dynamicPrefixes].filter(prefix => ![...keys].some(key => key.startsWith(prefix))), `${file} missing dynamic branches`).toEqual([])
    }
  })
  it('loads all three locale files as JSON objects', async () => {
    for (const file of LOCALES) {
      locales[file] = await loadLocale(file)
      expect(locales[file], file).toEqual(expect.any(Object))
    }
  })

  it('keeps identical key sets across zh-CN / en / en-US', async () => {
    const byLocale = Object.fromEntries(
      (await Promise.all(LOCALES.map(async (file) => [file, flattenKeys(await loadLocale(file))]))),
    ) as Record<string, string[]>

    for (const file of LOCALES) {
      byLocale[file].sort()
    }
    const base = byLocale['zh-CN.json']
    expect(base.length, 'zh-CN must declare keys').toBeGreaterThan(0)

    for (const file of ['en.json', 'en-US.json'] as const) {
      const missing = base.filter((key) => !byLocale[file].includes(key))
      const extra = byLocale[file].filter((key) => !base.includes(key))
      expect(missing, `${file} missing keys`).toEqual([])
      expect(extra, `${file} extra keys`).toEqual([])
    }
  })

  it('has no empty-string leaf values in any locale', async () => {
    for (const file of LOCALES) {
      const entries = leafEntries(await loadLocale(file))
      const empty = entries.filter(([, value]) => value === '' || (typeof value === 'string' && value.trim() === ''))
      expect(empty.map(([key]) => key), `${file} empty values`).toEqual([])
    }
  })

  it('keeps interpolation placeholders consistent across locales', async () => {
    const loaded = Object.fromEntries(
      await Promise.all(LOCALES.map(async (file) => [file, leafEntries(await loadLocale(file))])),
    ) as Record<string, Array<[string, unknown]>>

    const mismatches: string[] = []
    for (const [key, value] of loaded['zh-CN.json']) {
      if (typeof value !== 'string') continue
      const basePlaceholders = placeholders(value)
      if (basePlaceholders.length === 0) continue
      for (const other of ['en.json', 'en-US.json'] as const) {
        const otherEntry = loaded[other].find(([k]) => k === key)
        if (!otherEntry || typeof otherEntry[1] !== 'string') {
          mismatches.push(`${key} -> ${other} (missing)`);
          continue
        }
        const otherPlaceholders = placeholders(otherEntry[1])
        if (JSON.stringify(basePlaceholders) !== JSON.stringify(otherPlaceholders)) {
          mismatches.push(`${key}: zh-CN=${basePlaceholders} ${other}=${otherPlaceholders}`)
        }
      }
    }
    expect(mismatches).toEqual([])
  })
})
