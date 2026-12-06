import { describe, expect, it } from 'vitest'
import { datasetDetailTab } from '../../frontend/utils/datasetDetailTab'

describe('Dataset detail tab access', () => {
  it.each(['schema','profile','quality','slices','governance'])('keeps %s inaccessible without governance permission', tab => {
    expect(datasetDetailTab(tab, false)).toBe('overview')
  })
  it('preserves authorized governance and ordinary read tabs', () => {
    expect(datasetDetailTab('profile', true)).toBe('profile')
    expect(datasetDetailTab('governance', true)).toBe('schema')
    expect(datasetDetailTab('versions', false)).toBe('versions')
    expect(datasetDetailTab('tags', false)).toBe('tags')
  })
  it.each([['profile'], ['profile','quality'], {}, null, 1])('rejects malformed tab values', value => {
    expect(datasetDetailTab(value, true)).toBe('overview')
  })
})
