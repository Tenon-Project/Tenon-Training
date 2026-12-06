import { describe, expect, it, vi } from 'vitest'
import { loadDatasetVersions } from '../../../frontend/composables/loadDatasetVersions.ts'

const PROJECT_ID = 'd6687e3d-2da4-452e-a793-8ded00ba0913'
const DATASET_ID = '67923c9c-ffe2-4a81-bd31-ed567976e707'

function mockApi(payload: unknown) {
  return vi.fn(async () => payload) as unknown as Parameters<typeof loadDatasetVersions>[0]
}

describe('loadDatasetVersions nullable metadata', () => {
  it('accepts source_uri=null as "no source" instead of rejecting the whole catalog', async () => {
    const apiCall = mockApi({
      list: [
        {
          id: '3ef8fc5b-473e-4011-abdc-1d64e5519383',
          dataset_id: DATASET_ID,
          project_id: PROJECT_ID,
          version: 'v1',
          content_hash: '8b197d297cd734a5c2f49c14c8e18b514130295e02007500ce138b37ed1fa8dd',
          total_size_bytes: 7003402,
          source_uri: null,
          branch_id: '',
          parent_version_id: '',
          created_by_name: 'e2e_train_admin',
          created_at: '2026-11-26T14:07:48.480195+00:00',
          file_count: 258,
          sample_count: 128,
        },
      ],
      maxPage: 1,
      currentPage: 1,
    })

    const versions = await loadDatasetVersions(apiCall, PROJECT_ID, DATASET_ID)

    expect(versions).toHaveLength(1)
    expect(versions[0].version).toBe('v1')
    expect(versions[0].file_count).toBe(258)
  })

  it('still rejects a non-string, non-null source_uri', async () => {
    const apiCall = mockApi({
      list: [
        {
          id: '3ef8fc5b-473e-4011-abdc-1d64e5519383',
          dataset_id: DATASET_ID,
          project_id: PROJECT_ID,
          version: 'v1',
          source_uri: 42,
        },
      ],
      maxPage: 1,
      currentPage: 1,
    })

    await expect(loadDatasetVersions(apiCall, PROJECT_ID, DATASET_ID)).rejects.toThrow(
      'Dataset version metadata unavailable',
    )
  })
})
