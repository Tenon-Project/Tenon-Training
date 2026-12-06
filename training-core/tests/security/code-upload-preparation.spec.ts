import { describe, expect, it } from 'vitest'
import { parseCodeUploadCompletion, parseCodeUploadPreparation } from '../../frontend/composables/codeDeliveryParsers'

const projectId = 'e7b180a2-633a-4aaa-a901-ea9e838785fc'
const id = '7b935a0d-2fe3-472a-b194-9ebd68086e75'
const expected = { projectId, filename: 'source.zip', size: 4 }
const response = {
  id, upload_id: id, project_id: projectId, object_key: `code-uploads/${projectId}/${id}/source.zip`,
  content_hash: '', size_bytes: 4, source_filename: 'source.zip', archive_format: 'zip', status: 'pending_upload',
  presigned_put_url: 'https://storage.example/objects/plugin/example/source.zip',
}

describe('code upload preparation resource binding', () => {
  it('accepts only the server-owned digest contract and the exact file resource', () => {
    expect(parseCodeUploadPreparation(response, expected)).toEqual({
      id, object_key: response.object_key, presigned_put_url: response.presigned_put_url,
    })
  })

  it.each([
    { id: 'not-a-uuid' }, { upload_id: 'foreign' }, { project_id: 'f'.repeat(36) },
    { object_key: `code-uploads/${projectId}/${id}/../source.zip` },
    { size_bytes: 5 }, { size_bytes: '4' }, { size_bytes: null },
    { source_filename: 'different.zip' }, { archive_format: 'tar.gz' },
    { content_hash: 'a'.repeat(64) }, { status: 'ready' },
    { presigned_put_url: '' }, { presigned_put_url: null }, { unknown: true },
  ])('rejects mismatched and unknown response data %#', change => {
    expect(() => parseCodeUploadPreparation({ ...response, ...change }, expected)).toThrow()
  })

  it.each([null, [], true, 'upload', {}])('rejects malformed envelopes %#', value => {
    expect(() => parseCodeUploadPreparation(value, expected)).toThrow()
  })
})

const { presigned_put_url: _url, ...metadata } = response
const snapshot = {
  id: 'a852ce0f-71e6-43a6-a7c5-9c6828d2370e', project_id: projectId,
  repository_id: null, upload_package_id: id, source_kind: 'upload', commit_sha: '', content_hash: '',
  commit_subject: '', commit_author: '', committed_at: null,
  object_key: response.object_key, size_bytes: 4, branch: '', ref: 'source.zip', archive_format: 'zip',
  status: 'pending', created_at: null, error_message: '',
}
const completion = { ...metadata, status: 'verifying', snapshot }
const completionExpected = { ...expected, uploadId: id, objectKey: response.object_key }

describe('code upload completion resource and state binding', () => {
  it.each(['pending', 'running'])('accepts a verifying upload and a %s snapshot', status => {
    expect(parseCodeUploadCompletion({ ...completion, snapshot: { ...snapshot, status } }, completionExpected)).toEqual({ snapshotId: snapshot.id, status: 'verifying' })
  })

  it('accepts ready only after the server digest is available on both resources', () => {
    const digest = 'c'.repeat(64)
    expect(parseCodeUploadCompletion({ ...completion, status: 'ready', content_hash: digest,
      snapshot: { ...snapshot, status: 'ready', content_hash: digest } }, completionExpected)).toEqual({ snapshotId: snapshot.id, status: 'ready' })
  })

  it.each([
    { project_id: 'foreign' }, { upload_id: 'foreign' }, { object_key: 'foreign' },
    { size_bytes: '4' }, { content_hash: 'c'.repeat(64) }, { status: 'ready' }, { status: 'failed' },
    { snapshot: {} }, { snapshot: { ...snapshot, id: 'invalid' } },
    { snapshot: { ...snapshot, project_id: 'foreign' } }, { snapshot: { ...snapshot, upload_package_id: 'foreign' } },
    { snapshot: { ...snapshot, source_kind: 'git' } }, { snapshot: { ...snapshot, object_key: 'foreign' } },
    { snapshot: { ...snapshot, size_bytes: 5 } }, { snapshot: { ...snapshot, status: ['pending'] } },
    { snapshot: { ...snapshot, error_message: 'failed' } }, { snapshot: { ...snapshot, unknown: true } },
    { unknown: true },
  ])('rejects inconsistent resources, states, and unknown fields %#', change => {
    expect(() => parseCodeUploadCompletion({ ...completion, ...change }, completionExpected)).toThrow()
  })

  it.each([null, [], {}, false])('rejects an empty or malformed completion %#', value => {
    expect(() => parseCodeUploadCompletion(value, completionExpected)).toThrow()
  })
})
