import { describe, expect, it } from 'vitest'
import { canonicalUuid, sameUuid } from '../../../frontend/utils/uuid.ts'

describe('uuid helpers', () => {
  it('canonicalUuid strips hyphens and lowercases', () => {
    expect(canonicalUuid('8208BA98-7893-44F7-9D7E-9C26B997723B')).toBe('8208ba98789344f79d7e9c26b997723b')
    expect(canonicalUuid('8208ba98789344f79d7e9c26b997723b')).toBe('8208ba98789344f79d7e9c26b997723b')
  })

  it.each([
    { first: '47875dfd-8a91-4f96-9c77-6a3269ebef06', second: '47875dfd8a914f969c776a3269ebef06' },
    { first: '47875DFD8A914F969C776A3269EBEF06', second: '47875dfd-8a91-4f96-9c77-6a3269ebef06' },
    { first: 'same-id', second: 'same-id' },
  ])('sameUuid matches across hyphen and case variants', ({ first, second }) => {
    expect(sameUuid(first, second)).toBe(true)
  })

  it.each([
    { first: '47875dfd-8a91-4f96-9c77-6a3269ebef06', second: '8208ba98-7893-44f7-9d7e-9c26b997723b' },
    { first: '', second: '8208ba98' },
    { first: '8208ba98', second: '' },
    { first: '', second: '' },
  ])('sameUuid rejects different or empty ids', ({ first, second }) => {
    expect(sameUuid(first, second)).toBe(false)
  })
})
