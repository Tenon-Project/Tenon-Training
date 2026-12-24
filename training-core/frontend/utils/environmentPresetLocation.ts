import { sameUuid } from './uuid.ts'

interface PageReader {
  readPresets(page: number): Promise<unknown>
  readVersions(page: number): Promise<unknown>
}
interface PageResult { list: Array<Record<string, unknown>>; maxPage: number; currentPage: number }

function readPage(value: unknown, page: number): PageResult | null {
  if (!value || typeof value !== 'object') return null
  const raw = value as Record<string, unknown>
  if (!Array.isArray(raw.list) || raw.list.some(item => !item || typeof item !== 'object' || Array.isArray(item))) return null
  const maxPage = Number(raw.maxPage ?? 1), currentPage = Number(raw.currentPage ?? page)
  if (!Number.isSafeInteger(maxPage) || maxPage < 0 || currentPage !== page) return null
  return { list: raw.list, maxPage, currentPage }
}

async function findPage(read: (page: number) => Promise<unknown>, matches: (row: Record<string, unknown>) => boolean, signal: AbortSignal): Promise<number | null> {
  let maxPage = 1
  for (let page = 1; page <= maxPage; page++) {
    if (signal.aborted) return null
    const result = readPage(await read(page), page)
    if (signal.aborted || !result) return null
    if (result.list.some(matches)) return page
    maxPage = result.maxPage
    if (!result.list.length) break
  }
  return null
}

/** Resolve exact catalog and version pages through project-scoped authorized APIs.
 * Never fall back to the current/latest version if the historical reference is unavailable.
 */
export async function resolveEnvironmentPresetPages(project: string, preset: string, version: string, reader: PageReader, signal: AbortSignal): Promise<{ presetPage: number; versionPage: number } | null> {
  const scope = (row: Record<string, unknown>) => typeof row.project_id === 'string' && sameUuid(row.project_id, project)
  const presetPage = await findPage(reader.readPresets, row => scope(row) && typeof row.id === 'string' && sameUuid(row.id, preset), signal)
  if (!presetPage) return null
  const versionPage = await findPage(reader.readVersions, row => scope(row) && typeof row.id === 'string' && sameUuid(row.id, version)
    && typeof row.preset_id === 'string' && sameUuid(row.preset_id, preset), signal)
  return versionPage ? { presetPage, versionPage } : null
}
