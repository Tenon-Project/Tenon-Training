import { describe, expect, it } from 'vitest'
import { resolveDatasetVersionCompareSelection } from '../../../frontend/utils/datasetVersionCompare.ts'

describe('resolveDatasetVersionCompareSelection', () => {
  const versions = [{ id: 'v3' }, { id: 'v2' }, { id: 'v1' }]

  it('uses the requested current version as compare and its older row as base', () => {
    expect(resolveDatasetVersionCompareSelection(versions, 'v3')).toEqual({
      baseVersionId: 'v2',
      compareVersionId: 'v3',
    })
  })

  it('keeps the oldest version usable by choosing the nearest newer row as base', () => {
    expect(resolveDatasetVersionCompareSelection(versions, 'v1')).toEqual({
      baseVersionId: 'v2',
      compareVersionId: 'v1',
    })
  })

  it('does not trust malformed or unknown query values', () => {
    expect(resolveDatasetVersionCompareSelection(versions, ['v3'])).toEqual({
      baseVersionId: 'v2',
      compareVersionId: 'v3',
    })
    expect(resolveDatasetVersionCompareSelection(versions, 'unknown')).toEqual({
      baseVersionId: 'v2',
      compareVersionId: 'v3',
    })
  })
})
