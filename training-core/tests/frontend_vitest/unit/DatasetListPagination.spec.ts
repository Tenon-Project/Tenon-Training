import { describe, expect, it, vi } from 'vitest'
import { loadDatasetList } from '../../../frontend/composables/loadDatasetList'
import type { useTrainingApi } from '../../../frontend/composables/useTrainingApi'

function item(index: number) { return { id: `dataset-${index}`, project_id: 'project-1', name: `Dataset ${index}` } }

describe('Dataset list pagination', () => {
  it('does not continue an old collection after cancellation', async () => {
    let current = true
    const get = vi.fn(async () => {
      current = false
      return { list: Array.from({ length: 200 }, (_, index) => item(index)), maxPage: 2, currentPage: 1 }
    })
    const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async fn => fn({ get, post: vi.fn(), put: vi.fn(), delete: vi.fn() })
    await expect(loadDatasetList(apiCall, 'project-1', () => current)).rejects.toThrow()
    expect(get).toHaveBeenCalledTimes(1)
  })
  it('loads beyond the first API page before applying client-side filters', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ list: Array.from({ length: 200 }, (_, index) => item(index)), maxPage: 2, currentPage: 1 })
      .mockResolvedValueOnce({ list: Array.from({ length: 25 }, (_, index) => item(200 + index)), maxPage: 2, currentPage: 2 })
    const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async fn => fn({ get, post: vi.fn(), put: vi.fn(), delete: vi.fn() })
    const items = await loadDatasetList(apiCall, 'project-1')
    expect(items).toHaveLength(225)
    expect(items.find(value => value.name === 'Dataset 224')?.id).toBe('dataset-224')
    expect(get.mock.calls[1][0]).toContain('page=2')
    expect(get.mock.calls[0][0]).toContain('pageSize=200')
  })

  it('preserves a real empty page and rejects duplicate or invalid pagination', async () => {
    const get = vi.fn().mockResolvedValue({ list: [], maxPage: 0, currentPage: 1 })
    const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async fn => fn({ get, post: vi.fn(), put: vi.fn(), delete: vi.fn() })
    expect(await loadDatasetList(apiCall, 'project-1')).toEqual([])
    get.mockResolvedValue({ list: [item(0), item(0)], maxPage: 1, currentPage: 1 })
    await expect(loadDatasetList(apiCall, 'project-1')).rejects.toThrow()
    get.mockResolvedValue({ list: [], maxPage: 1000, currentPage: 1 })
    await expect(loadDatasetList(apiCall, 'project-1')).rejects.toThrow()
  })
})
