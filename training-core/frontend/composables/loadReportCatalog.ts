import type { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { parseReportCatalog, type ExperimentReportRecord } from '../utils/experimentReport.ts'

export async function loadReportCatalog(apiCall: ReturnType<typeof useTrainingApi>['apiCall'], projectId: string, experimentId: string): Promise<ExperimentReportRecord[]> {
  const pageSize = 200
  const records: ExperimentReportRecord[] = []
  const ids = new Set<string>()
  let total = 0
  for (let page = 1; page <= 3; page++) {
    const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.reports.list(projectId, {
      view: 'catalog', limit: pageSize, page,
      ...(experimentId ? { experiment_id: experimentId } : {}),
    })), { silent: true })
    const catalog = parseReportCatalog(response)
    if (page === 1) total = catalog.total
    if (catalog.page !== page || catalog.page_size !== pageSize || catalog.total !== total) throw new Error('Training report catalog changed during loading')
    for (const record of catalog.list) {
      if (ids.has(record.id)) throw new Error('Training report catalog contains duplicate entries')
      ids.add(record.id)
      records.push(record)
    }
    if (records.length === total) return records
    if (catalog.list.length !== pageSize) throw new Error('Training report catalog is incomplete')
  }
  throw new Error('Training report catalog is incomplete')
}
