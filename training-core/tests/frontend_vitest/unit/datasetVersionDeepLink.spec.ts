import { describe, expect, it } from 'vitest'
import { resolveDatasetVersionPrefill } from '../../../frontend/utils/datasetVersionDeepLink'

describe('dataset version deep link resolver', () => {
  const options = [{ id: 'version-a' }, { id: 'version-b' }]

  it('does not change an ordinary submit route without a query', () => {
    expect(resolveDatasetVersionPrefill(undefined, options)).toEqual({ status: 'absent' })
  })

  it('matches only a version returned by the current project-scoped list', () => {
    expect(resolveDatasetVersionPrefill('version-b', options)).toEqual({ status: 'matched', id: 'version-b' })
    expect(resolveDatasetVersionPrefill('other-project-version', options)).toEqual({ status: 'invalid' })
  })

  it('rejects ambiguous query arrays and whitespace-only values safely', () => {
    expect(resolveDatasetVersionPrefill(['version-a'], options)).toEqual({ status: 'invalid' })
    expect(resolveDatasetVersionPrefill('   ', options)).toEqual({ status: 'absent' })
  })
})
