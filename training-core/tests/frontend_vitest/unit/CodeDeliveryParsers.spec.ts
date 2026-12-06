import { describe, expect, it } from 'vitest'
import {
  parseCodeRepositoryList,
  parseCodeSnapshotBrowser,
  parseCodeSnapshotList,
  parseProjectName,
  parseTrainingSecretList,
} from '../../../frontend/composables/codeDeliveryParsers.ts'

const repository = {
  id: 'repo-public-id',
  project_id: 'project-1',
  url: 'https://github.com/skyfsj/Tenon-UI.git',
  credential_ref: '',
  default_branch: 'main',
  status: 'active',
  created_at: '2026-08-24T11:00:00Z',
  updated_at: '2026-08-24T11:00:00Z',
}

const snapshot = {
  id: 'snapshot-1',
  project_id: 'project-1',
  repository_id: 'repo-public-id',
  upload_package_id: null,
  source_kind: 'git',
  commit_sha: '',
  commit_subject: '', commit_author: '', committed_at: null,
  content_hash: '',
  object_key: '',
  size_bytes: 0,
  branch: 'main',
  ref: 'main',
  archive_format: 'tar.gz',
  status: 'failed',
  error_message: 'backend detail must not be rendered by the page',
  created_at: '2026-08-24T11:02:00Z',
}

describe('code delivery response parsers', () => {
  it('只允许有界栅格图片内容，拒绝活动图片MIME和任意URL', () => {
    const result = { snapshot_id: 'snapshot-1', entries: [], selected_path: 'image.png', preview: {
      path: 'image.png', kind: 'image', mime_type: 'image/png', size_bytes: 3, content: 'AAAA', truncated: false,
    } }
    expect(parseCodeSnapshotBrowser(result).preview?.kind).toBe('image')
    expect(() => parseCodeSnapshotBrowser({ ...result, preview: { ...result.preview, mime_type: 'image/svg+xml' } })).toThrow()
    expect(() => parseCodeSnapshotBrowser({ ...result, preview: { ...result.preview, content: 'https://example.test/x' } })).toThrow()
  })
  it('parses the real project, repository, snapshot, and secret envelopes', () => {
    expect(parseProjectName({ name: '视觉验收项目' })).toBe('视觉验收项目')
    expect(parseCodeRepositoryList({ list: [repository] })).toEqual([{
      id: repository.id,
      project_id: repository.project_id,
      url: repository.url,
      credential_ref: repository.credential_ref,
      default_branch: repository.default_branch,
      status: repository.status,
      created_at: repository.created_at,
      updated_at: repository.updated_at,
    }])
    expect(parseCodeSnapshotList({ list: [snapshot] })[0]).toMatchObject({
      id: snapshot.id,
      source_kind: 'git',
      status: 'failed',
      error_message: snapshot.error_message,
    })
    expect(parseTrainingSecretList({ list: [{ name: 'registry', host_secret_ref: 'plugin-secret://ref', revoked_at: null }] })).toEqual([
      { name: 'registry', host_secret_ref: 'plugin-secret://ref', revoked_at: null },
    ])
  })

  it('rejects null envelopes and malformed fields instead of showing a false empty page', () => {
    expect(() => parseProjectName(null)).toThrow()
    expect(() => parseCodeRepositoryList(null)).toThrow()
    expect(() => parseCodeSnapshotList({ list: [{ ...snapshot, status: null }] })).toThrow()
    expect(() => parseTrainingSecretList({ list: [{ name: 'registry', host_secret_ref: null, revoked_at: null }] })).toThrow()
  })

  it('parses the bounded snapshot tree and read-only preview contract', () => {
    const parsed = parseCodeSnapshotBrowser({
      snapshot_id: 'snapshot-1',
      entries: [
        { path: 'src', name: 'src', kind: 'directory', size_bytes: 0, mime_type: 'inode/directory' },
        { path: 'src/train.py', name: 'train.py', kind: 'file', size_bytes: 18, mime_type: 'text/x-python' },
      ],
      selected_path: 'src/train.py',
      preview: {
        path: 'src/train.py',
        kind: 'text',
        mime_type: 'text/x-python',
        size_bytes: 18,
        content: "print('ready')\n",
        truncated: false,
      },
    })

    expect(parsed.entries[1]?.kind).toBe('file')
    expect(parsed.preview?.content).toContain('ready')
    expect(() => parseCodeSnapshotBrowser({
      snapshot_id: 'snapshot-1',
      entries: [],
      selected_path: null,
      preview: null,
      object_key: 'must-not-cross-the-contract',
    })).toThrow()
  })
})
