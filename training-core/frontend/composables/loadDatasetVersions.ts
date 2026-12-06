import type { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { sameUuid as sameId, canonicalUuid } from '../utils/uuid.ts'

export interface DatasetVersionEntry {
  id: string
  version: string
  project_id?: string
  dataset_id?: string
  branch_id?: string
  parent_version_id?: string
  content_hash?: string
  source_uri?: string
  total_size_bytes?: number
  file_count?: number
  sample_count?: number | null
  created_by_name?: string
  created_at?: string | null
}

function parseVersion(value: unknown, projectId: string, datasetId: string): DatasetVersionEntry {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('Dataset version unavailable')
  const row = value as Record<string, unknown>
  if (typeof row.id !== 'string' || !row.id || typeof row.version !== 'string' || !row.version) throw new Error('Dataset version unavailable')
  // 可空字符串字段：后端存在性字段（如 source_uri）用 null 表示「无来源」，
  // 与省略该字段同义；只拒绝「存在且不是字符串」的非空错误类型。
  for (const field of ['project_id', 'dataset_id', 'branch_id', 'parent_version_id', 'content_hash', 'source_uri', 'created_by_name']) {
    const fieldValue = row[field]
    if (fieldValue !== undefined && fieldValue !== null && typeof fieldValue !== 'string') throw new Error('Dataset version metadata unavailable')
  }
  if ((typeof row.project_id === 'string' && !sameId(row.project_id, projectId)) || (typeof row.dataset_id === 'string' && !sameId(row.dataset_id, datasetId))) throw new Error('Dataset version scope unavailable')
  for (const field of ['total_size_bytes', 'file_count', 'sample_count']) {
    if (row[field] !== undefined && !(field === 'sample_count' && row[field] === null)
      && (typeof row[field] !== 'number' || !Number.isSafeInteger(row[field]) || row[field] < 0)) throw new Error('Dataset version counts unavailable')
  }
  if (row.created_at !== undefined && row.created_at !== null && typeof row.created_at !== 'string') throw new Error('Dataset version timestamp unavailable')
  return {
    id: row.id, version: row.version, project_id: row.project_id as string | undefined,
    dataset_id: row.dataset_id as string | undefined, branch_id: row.branch_id as string | undefined,
    parent_version_id: row.parent_version_id as string | undefined, content_hash: row.content_hash as string | undefined,
    source_uri: row.source_uri as string | undefined,
    total_size_bytes: row.total_size_bytes as number | undefined, file_count: row.file_count as number | undefined,
    sample_count: row.sample_count as number | null | undefined, created_by_name: row.created_by_name as string | undefined,
    created_at: row.created_at as string | null | undefined,
  }
}

export async function loadDatasetVersions(apiCall: ReturnType<typeof useTrainingApi>['apiCall'], projectId: string, datasetId: string, isCurrent: () => boolean = () => true): Promise<DatasetVersionEntry[]> {
  const items: DatasetVersionEntry[] = []
  const ids = new Set<string>()
  let pages = 0
  for (let page = 1; page <= 50; page++) {
    if (!isCurrent()) throw new Error('Dataset version loading cancelled')
    const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.projects.datasetVersions(projectId, datasetId, { page, pageSize: 200 })), { silent: true })
    if (!isCurrent()) throw new Error('Dataset version loading cancelled')
    if (typeof response !== 'object' || response === null || Array.isArray(response)) throw new Error('Dataset version page unavailable')
    const data = response as Record<string, unknown>
    if (!Array.isArray(data.list) || typeof data.maxPage !== 'number' || !Number.isInteger(data.maxPage) || data.maxPage < 0 || data.maxPage > 50 || data.currentPage !== page) throw new Error('Dataset version pagination unavailable')
    if (page === 1) pages = data.maxPage
    if (pages !== data.maxPage) throw new Error('Dataset version catalog changed')
    if (data.list.length > 200 || (page < pages && data.list.length !== 200) || (pages > 0 && !data.list.length) || (pages === 0 && data.list.length)) throw new Error('Dataset version page incomplete')
    for (const value of data.list) {
      const row = parseVersion(value, projectId, datasetId)
      const id = canonicalUuid(row.id)
      if (ids.has(id)) throw new Error('Dataset version catalog contains duplicates')
      ids.add(id)
      items.push(row)
    }
    if (page >= pages) return items
  }
  throw new Error('Dataset version catalog exceeds supported size')
}
