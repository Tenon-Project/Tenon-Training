import { parseExperimentDetail, parseExperimentJob } from './experimentDetailParsers.ts'
import { canonicalUuid, sameUuid } from '../utils/uuid.ts'
import type { TrainingExperimentDetailItem, TrainingJobListItem } from '../types/experimentDetail.ts'

export interface ProjectActivityPage<T> { list: T[]; total: number; page: number; pageSize: number; maxPage: number }
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid project activity payload')
  return value as Record<string, unknown>
}
export function parseProjectActivityPage<T>(value: unknown, requestedPage: number, pageSize: number, parseItem: (value: unknown) => T & { id: string }): ProjectActivityPage<T> {
  const payload = record(value), total = payload.total, currentPage = payload.currentPage, maxPage = payload.maxPage
  if (typeof total !== 'number' || !Number.isSafeInteger(total) || total < 0 || payload.pageSize !== pageSize
    || typeof currentPage !== 'number' || !Number.isSafeInteger(currentPage) || currentPage < 1
    || maxPage !== Math.ceil(total / pageSize) || !Array.isArray(payload.list)) throw new Error('Invalid project activity pagination')
  const effective = total === 0 ? 1 : Math.min(requestedPage, Math.ceil(total / pageSize))
  if (currentPage !== (total === 0 ? requestedPage : effective)) throw new Error('Invalid project activity page')
  const expectedLength = Math.max(0, Math.min(pageSize, total - (requestedPage - 1) * pageSize))
  if (payload.list.length !== expectedLength) throw new Error('Incomplete project activity page')
  const ids = new Set<string>()
  const list = payload.list.map(value => {
    const item = parseItem(value), id = canonicalUuid(item.id)
    if (ids.has(id)) throw new Error('Duplicate project activity')
    ids.add(id); return item
  })
  return { list, total, page: effective, pageSize, maxPage: Math.ceil(total / pageSize) }
}
export function parseProjectExperiment(value: unknown, projectId: string): TrainingExperimentDetailItem {
  const row = record(value)
  if (typeof row.id !== 'string') throw new Error('Invalid project experiment identifier')
  const item = parseExperimentDetail(value, row.id)
  if (!sameUuid(item.project_id, projectId)) throw new Error('Invalid project experiment scope')
  return item
}
export function parseProjectJob(value: unknown, projectId: string): TrainingJobListItem { return parseExperimentJob(value, projectId) }
