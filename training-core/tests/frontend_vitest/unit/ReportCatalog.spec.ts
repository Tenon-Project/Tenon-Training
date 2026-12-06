import { describe, expect, it, vi } from 'vitest'
import { loadReportCatalog } from '../../../frontend/composables/loadReportCatalog'
import { parseReportCatalog } from '../../../frontend/utils/experimentReport'
import type { useTrainingApi } from '../../../frontend/composables/useTrainingApi'

function summary(index: number) {
  return { id: `report-${index}`, project_id: 'project-1', title: `Report ${index}`, format: 'markdown', size_bytes: 100, created_by_user_id: 1 }
}

function page(number: number, total = 500) {
  const offset = (number - 1) * 200
  return { list: Array.from({ length: Math.min(200, total - offset) }, (_, index) => summary(offset + index)), total, page: number, page_size: 200 }
}

describe('Report catalog', () => {
  it('loads all 500 summaries in at most three bounded requests', async () => {
    const get = vi.fn().mockResolvedValueOnce(page(1)).mockResolvedValueOnce(page(2)).mockResolvedValueOnce(page(3))
    const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async fn => fn({ get, post: vi.fn(), put: vi.fn(), delete: vi.fn() })
    const reports = await loadReportCatalog(apiCall, 'project-1', 'experiment-1')
    expect(reports).toHaveLength(500)
    expect(reports.at(-1)?.id).toBe('report-499')
    expect(get).toHaveBeenCalledTimes(3)
    expect(get.mock.calls[2][0]).toContain('page=3')
    expect(get.mock.calls[0][0]).toContain('view=catalog')
    expect(reports.every(report => report.snapshot === undefined)).toBe(true)
  })

  it('stops after an empty catalog and rejects snapshot or unknown fields', async () => {
    expect(parseReportCatalog({ list: [], total: 0, page: 1, page_size: 200 }).list).toEqual([])
    expect(() => parseReportCatalog({ ...page(1, 1), extra: true })).toThrow()
    expect(() => parseReportCatalog({ ...page(1, 1), list: [{ ...summary(0), snapshot: { markdown: 'private' } }] })).toThrow()
  })

  it('does not silently accept missing entries or a changed catalog total', async () => {
    for (const response of [{ ...page(2), total: 499 }, { ...page(2), list: [] }]) {
      const get = vi.fn().mockResolvedValueOnce(page(1)).mockResolvedValueOnce(response)
      const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async fn => fn({ get, post: vi.fn(), put: vi.fn(), delete: vi.fn() })
      await expect(loadReportCatalog(apiCall, 'project-1', '')).rejects.toThrow()
    }
  })
})
