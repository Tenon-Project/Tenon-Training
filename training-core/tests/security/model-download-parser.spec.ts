import { describe, expect, it } from 'vitest'
import { parseDownloadUrlResponse } from '../../frontend/composables/modelRegistryParsers.ts'

const response = { download_url: 'https://objects.example.test/model.bin', object_key: 'models/model.bin', expires_seconds: 900 }

describe('model artifact download response', () => {
  it('accepts the version metadata returned with a real download contract', () => {
    expect(parseDownloadUrlResponse({ ...response, version: 2, stage: 'draft' }).download_url).toBe(response.download_url)
  })
  it.each(['javascript:alert(1)', 'data:text/html,test', 'file:///tmp/model'])('rejects unsafe URL protocols: %s', url => {
    expect(() => parseDownloadUrlResponse({ ...response, download_url: url })).toThrow()
  })
  it.each([{ ...response, expires_seconds: 0 }, { ...response, object_key: null }, { ...response, download_url: '' }])('rejects incomplete response metadata', value => {
    expect(() => parseDownloadUrlResponse(value)).toThrow()
  })
})
