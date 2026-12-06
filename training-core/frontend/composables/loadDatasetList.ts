import type { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { parseDatasetListResponse, type DatasetListItem } from '../utils/datasetList.ts'

export async function loadDatasetList(apiCall: ReturnType<typeof useTrainingApi>['apiCall'], projectId: string, isCurrent: () => boolean = () => true): Promise<DatasetListItem[]> {
  const items: DatasetListItem[] = []
  const ids = new Set<string>()
  let pages = 0
  for (let page = 1; page <= 50; page++) {
    if (!isCurrent()) throw new Error('Dataset list loading cancelled')
    const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.projects.datasets(projectId, { page, pageSize: 200 })), { silent: true })
    if (!isCurrent()) throw new Error('Dataset list loading cancelled')
    if (typeof response !== 'object' || response === null || Array.isArray(response)) throw new Error('Dataset page unavailable')
    const data = response as Record<string, unknown>
    if (typeof data.maxPage !== 'number' || !Number.isInteger(data.maxPage) || data.maxPage < 0 || data.maxPage > 50 || data.currentPage !== page) throw new Error('Dataset pagination unavailable')
    if (page === 1) pages = data.maxPage
    if (data.maxPage !== pages) throw new Error('Dataset list changed during loading')
    const rows = parseDatasetListResponse(data)
    if (rows.length > 200 || (page < pages && rows.length !== 200) || (pages > 0 && !rows.length)) throw new Error('Dataset page incomplete')
    for (const row of rows) {
      if (ids.has(row.id)) throw new Error('Dataset page contains duplicates')
      ids.add(row.id)
      items.push(row)
    }
    if (page >= pages) return items
  }
  throw new Error('Dataset list exceeds supported size')
}
