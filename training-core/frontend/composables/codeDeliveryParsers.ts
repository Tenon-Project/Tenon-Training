export interface CodeRepository {
  id: string
  project_id: string
  url: string
  web_url?: string
  can_open?: boolean
  managed?: boolean
  can_edit?: boolean
  credential_ref: string
  default_branch: string
  status: string
  created_at: string | null
  updated_at: string | null
}

export interface CodeSnapshot {
  id: string
  project_id: string
  repository_id: string | null
  upload_package_id: string | null
  source_kind: string
  commit_sha: string
  commit_subject: string
  commit_author: string
  committed_at: string | null
  content_hash: string
  object_key: string
  size_bytes: number
  branch: string
  ref: string
  archive_format: string
  status: string
  created_at: string | null
  error_message: string
}

export interface TrainingSecret {
  name: string
  host_secret_ref: string
  revoked_at: string | null
}

export type CodeArchiveEntryKind = 'file' | 'directory'
export type CodeArchivePreviewKind = 'text' | 'binary' | 'image'

export interface CodeArchiveEntry {
  path: string
  name: string
  kind: CodeArchiveEntryKind
  size_bytes: number
  mime_type: string
}

export interface CodeArchivePreview {
  path: string
  kind: CodeArchivePreviewKind
  mime_type: string
  size_bytes: number
  content: string | null
  truncated: boolean
}

export interface CodeSnapshotBrowser {
  snapshot_id: string
  entries: CodeArchiveEntry[]
  selected_path: string | null
  preview: CodeArchivePreview | null
}

interface ListEnvelope {
  list: unknown[]
}

export interface CodeUploadPreparation {
  id: string
  object_key: string
  presigned_put_url: string
}

export interface CodeUploadCompletion {
  snapshotId: string
  status: 'verifying' | 'ready'
}

export function parseCodeUploadCompletion(value: unknown, expected: { projectId: string; uploadId: string; objectKey: string; filename: string; size: number }): CodeUploadCompletion {
  const record = asRecord(value, 'codeUploadCompletion')
  rejectUnknownFields(record, ['id', 'upload_id', 'project_id', 'object_key', 'content_hash', 'size_bytes', 'source_filename', 'archive_format', 'status', 'snapshot'], 'codeUploadCompletion')
  const snapshot = asRecord(record.snapshot, 'codeUploadCompletion.snapshot')
  rejectUnknownFields(snapshot, ['id', 'project_id', 'repository_id', 'upload_package_id', 'source_kind', 'commit_sha', 'commit_subject', 'commit_author', 'committed_at', 'content_hash', 'object_key', 'size_bytes', 'branch', 'ref', 'archive_format', 'status', 'created_at', 'error_message'], 'codeUploadCompletion.snapshot')
  const summary = parseCommitSummary(snapshot)
  if (summary.commit_subject || summary.commit_author || summary.committed_at !== null) throw new Error('codeUploadCompletion 提交摘要非法')
  const format = expected.filename.toLowerCase().endsWith('.zip') ? 'zip' : 'tar.gz'
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
  if (!uuid.test(expected.projectId) || !uuid.test(expected.uploadId)
    || expected.objectKey !== `code-uploads/${expected.projectId}/${expected.uploadId}/source.${format.replace('.', '_')}`
    || record.id !== expected.uploadId || record.upload_id !== expected.uploadId
    || record.project_id !== expected.projectId || record.object_key !== expected.objectKey
    || record.source_filename !== expected.filename || record.size_bytes !== expected.size
    || !Number.isSafeInteger(record.size_bytes) || expected.size <= 0 || record.archive_format !== format
    || !uuid.test(asString(snapshot.id, 'codeUploadCompletion.snapshot.id'))
    || snapshot.project_id !== expected.projectId || snapshot.upload_package_id !== expected.uploadId
    || snapshot.source_kind !== 'upload' || snapshot.repository_id !== null
    || snapshot.object_key !== expected.objectKey || snapshot.size_bytes !== expected.size
    || snapshot.archive_format !== format || snapshot.commit_sha !== '' || snapshot.branch !== ''
    || snapshot.ref !== expected.filename || snapshot.error_message !== ''
    || snapshot.content_hash !== record.content_hash
    || (snapshot.created_at !== null && typeof snapshot.created_at !== 'string')) throw new Error('codeUploadCompletion 响应资源不一致')
  const status = asEnum(record.status, 'codeUploadCompletion.status', ['verifying', 'ready'] as const)
  const snapshotStatus = asEnum(snapshot.status, 'codeUploadCompletion.snapshot.status', ['pending', 'running', 'ready'] as const)
  const digest = asString(record.content_hash, 'codeUploadCompletion.content_hash')
  if (status === 'ready' ? snapshotStatus !== 'ready' || !/^[0-9a-f]{64}$/.test(digest)
    : !['pending', 'running'].includes(snapshotStatus) || digest !== '') throw new Error('codeUploadCompletion 响应状态不一致')
  return { snapshotId: snapshot.id as string, status }
}

export function parseCodeUploadPreparation(value: unknown, expected: { projectId: string; filename: string; size: number }): CodeUploadPreparation {
  const record = asRecord(value, 'codeUpload')
  rejectUnknownFields(record, ['id', 'upload_id', 'project_id', 'object_key', 'content_hash', 'size_bytes', 'source_filename', 'archive_format', 'status', 'presigned_put_url'], 'codeUpload')
  const id = asString(record.id, 'codeUpload.id')
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
  const format = expected.filename.toLowerCase().endsWith('.zip') ? 'zip' : 'tar.gz'
  const objectKey = `code-uploads/${expected.projectId}/${id}/source.${format.replace('.', '_')}`
  if (!uuid.test(id) || !uuid.test(expected.projectId) || record.upload_id !== id
    || record.project_id !== expected.projectId || record.object_key !== objectKey
    || record.size_bytes !== expected.size || !Number.isSafeInteger(record.size_bytes) || expected.size <= 0
    || record.source_filename !== expected.filename || record.archive_format !== format
    || record.content_hash !== '' || record.status !== 'pending_upload') throw new Error('codeUpload 响应资源不一致')
  const url = asString(record.presigned_put_url, 'codeUpload.presigned_put_url')
  if (!url) throw new Error('codeUpload 上传地址缺失')
  return { id, object_key: objectKey, presigned_put_url: url }
}

function asRecord(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new Error(`${label} 响应格式非法`)
  }
  return value as Record<string, unknown>
}

function asString(value: unknown, label: string): string {
  if (typeof value !== 'string') throw new Error(`${label} 字段格式非法`)
  return value
}

function parseCommitSummary(record: Record<string, unknown>): Pick<CodeSnapshot, 'commit_subject' | 'commit_author' | 'committed_at'> {
  const subject = asString(record.commit_subject, 'commit_subject')
  const author = asString(record.commit_author, 'commit_author')
  const timestamp = asNullableString(record.committed_at, 'committed_at')
  if (subject.length > 1000 || author.length > 255 || /\p{Cc}/u.test(subject + author)
    || (timestamp !== null && (!/(?:Z|[+-]\d{2}:\d{2})$/.test(timestamp) || !Number.isFinite(Date.parse(timestamp))))
    || (record.source_kind === 'upload' && (subject || author || timestamp !== null))) throw new Error('提交摘要格式非法')
  return { commit_subject: subject, commit_author: author, committed_at: timestamp }
}

function asNullableString(value: unknown, label: string): string | null {
  if (value !== null && typeof value !== 'string') throw new Error(`${label} 字段格式非法`)
  return value
}

function asNumber(value: unknown, label: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) throw new Error(`${label} 字段格式非法`)
  return value
}

function asBoolean(value: unknown, label: string): boolean {
  if (typeof value !== 'boolean') throw new Error(`${label} 字段格式非法`)
  return value
}

function asEnum<T extends string>(value: unknown, label: string, values: readonly T[]): T {
  if (typeof value !== 'string' || !values.includes(value as T)) throw new Error(`${label} 字段格式非法`)
  return value as T
}

function rejectUnknownFields(record: Record<string, unknown>, allowed: readonly string[], label: string): void {
  const allowedSet = new Set(allowed)
  const unknown = Object.keys(record).filter(key => !allowedSet.has(key))
  if (unknown.length > 0) throw new Error(`${label} 包含未知字段`)
}

function asListEnvelope(value: unknown, label: string): ListEnvelope {
  const record = asRecord(value, label)
  if (!Array.isArray(record.list)) throw new Error(`${label}.list 字段格式非法`)
  return { list: record.list }
}

export function parseProjectName(value: unknown): string {
  return asString(asRecord(value, 'project').name, 'project.name')
}

export function parseRepositoryProvisioningFailure(value: unknown): boolean {
  return asRecord(value, 'repositories').provisioning_failed === true
}

export function parseCodeRepositoryList(value: unknown): CodeRepository[] {
  const envelope = asListEnvelope(value, 'repositories')
  return envelope.list.map((item, index) => {
    const record = asRecord(item, `repositories[${index}]`)
    return {
      id: asString(record.id, `repositories[${index}].id`),
      project_id: asString(record.project_id, `repositories[${index}].project_id`),
      url: asString(record.url, `repositories[${index}].url`),
      ...(Object.prototype.hasOwnProperty.call(record, 'web_url') ? { web_url: asString(record.web_url, `repositories[${index}].web_url`) } : {}),
      ...(Object.prototype.hasOwnProperty.call(record, 'can_open') ? { can_open: asBoolean(record.can_open, `repositories[${index}].can_open`) } : {}),
      ...(Object.prototype.hasOwnProperty.call(record, 'managed') ? { managed: asBoolean(record.managed, `repositories[${index}].managed`) } : {}),
      ...(Object.prototype.hasOwnProperty.call(record, 'can_edit') ? { can_edit: asBoolean(record.can_edit, `repositories[${index}].can_edit`) } : {}),
      credential_ref: asString(record.credential_ref, `repositories[${index}].credential_ref`),
      default_branch: asString(record.default_branch, `repositories[${index}].default_branch`),
      status: asString(record.status, `repositories[${index}].status`),
      created_at: asNullableString(record.created_at, `repositories[${index}].created_at`),
      updated_at: asNullableString(record.updated_at, `repositories[${index}].updated_at`),
    }
  })
}

export function parseCodeSnapshotList(value: unknown): CodeSnapshot[] {
  const envelope = asListEnvelope(value, 'snapshots')
  return envelope.list.map((item, index) => {
    const record = asRecord(item, `snapshots[${index}]`)
    return {
      id: asString(record.id, `snapshots[${index}].id`),
      project_id: asString(record.project_id, `snapshots[${index}].project_id`),
      repository_id: asNullableString(record.repository_id, `snapshots[${index}].repository_id`),
      upload_package_id: asNullableString(record.upload_package_id, `snapshots[${index}].upload_package_id`),
      source_kind: asString(record.source_kind, `snapshots[${index}].source_kind`),
      commit_sha: asString(record.commit_sha, `snapshots[${index}].commit_sha`),
      ...parseCommitSummary(record),
      content_hash: asString(record.content_hash, `snapshots[${index}].content_hash`),
      object_key: asString(record.object_key, `snapshots[${index}].object_key`),
      size_bytes: typeof record.size_bytes === 'number' ? record.size_bytes : (() => {
        throw new Error(`snapshots[${index}].size_bytes 字段格式非法`)
      })(),
      branch: asString(record.branch, `snapshots[${index}].branch`),
      ref: asString(record.ref, `snapshots[${index}].ref`),
      archive_format: asString(record.archive_format, `snapshots[${index}].archive_format`),
      status: asString(record.status, `snapshots[${index}].status`),
      created_at: asNullableString(record.created_at, `snapshots[${index}].created_at`),
      error_message: asString(record.error_message, `snapshots[${index}].error_message`),
    }
  })
}

export function parseTrainingSecretList(value: unknown): TrainingSecret[] {
  const envelope = asListEnvelope(value, 'secrets')
  return envelope.list.map((item, index) => {
    const record = asRecord(item, `secrets[${index}]`)
    return {
      name: asString(record.name, `secrets[${index}].name`),
      host_secret_ref: asString(record.host_secret_ref, `secrets[${index}].host_secret_ref`),
      revoked_at: asNullableString(record.revoked_at, `secrets[${index}].revoked_at`),
    }
  })
}

export interface CodeBranch {
  name: string
}

export interface CodeCommit {
  sha: string
  short_sha: string
  subject: string
  message: string
  author_name: string
  committed_at: string
}

export interface CodeTreeEntry {
  name: string
  path: string
  kind: 'file' | 'directory'
  size_bytes: number
}

export interface CodeBranchList {
  list: CodeBranch[]
  page: number
  limit: number
  has_more: boolean
  default_branch: string
}

export interface CodeCommitList {
  list: CodeCommit[]
  ref: string
  page: number
  limit: number
  has_more: boolean
}

export interface CodeTreeList {
  commit: string
  path: string
  entries: CodeTreeEntry[]
}

export interface CodeFileContent {
  commit: string
  path: string
  size_bytes: number
  encoding: 'base64'
  content: string
}

export function parseCodeBranchList(value: unknown): CodeBranchList {
  const record = asRecord(value, 'branches')
  rejectUnknownFields(record, ['list', 'page', 'limit', 'has_more', 'default_branch'], 'branches')
  if (!Array.isArray(record.list)) throw new Error('branches.list 字段格式非法')
  return {
    list: record.list.map((item, index) => {
      const branch = asRecord(item, `branches.list[${index}]`)
      rejectUnknownFields(branch, ['name'], `branches.list[${index}]`)
      return { name: asString(branch.name, `branches.list[${index}].name`) }
    }),
    page: asNumber(record.page, 'branches.page'),
    limit: asNumber(record.limit, 'branches.limit'),
    has_more: asBoolean(record.has_more, 'branches.has_more'),
    default_branch: asString(record.default_branch, 'branches.default_branch'),
  }
}

export function parseCodeCommitList(value: unknown): CodeCommitList {
  const record = asRecord(value, 'commits')
  rejectUnknownFields(record, ['list', 'ref', 'page', 'limit', 'has_more'], 'commits')
  if (!Array.isArray(record.list)) throw new Error('commits.list 字段格式非法')
  return {
    list: record.list.map((item, index) => {
      const commit = asRecord(item, `commits.list[${index}]`)
      rejectUnknownFields(
        commit,
        ['sha', 'short_sha', 'subject', 'message', 'author_name', 'committed_at'],
        `commits.list[${index}]`,
      )
      return {
        sha: asString(commit.sha, `commits.list[${index}].sha`),
        short_sha: asString(commit.short_sha, `commits.list[${index}].short_sha`),
        subject: asString(commit.subject, `commits.list[${index}].subject`),
        message: asString(commit.message, `commits.list[${index}].message`),
        author_name: asString(commit.author_name, `commits.list[${index}].author_name`),
        committed_at: asString(commit.committed_at, `commits.list[${index}].committed_at`),
      }
    }),
    ref: asString(record.ref, 'commits.ref'),
    page: asNumber(record.page, 'commits.page'),
    limit: asNumber(record.limit, 'commits.limit'),
    has_more: asBoolean(record.has_more, 'commits.has_more'),
  }
}

export function parseCodeTreeList(value: unknown): CodeTreeList {
  const record = asRecord(value, 'tree')
  rejectUnknownFields(record, ['commit', 'path', 'entries'], 'tree')
  if (!Array.isArray(record.entries)) throw new Error('tree.entries 字段格式非法')
  return {
    commit: asString(record.commit, 'tree.commit'),
    path: asString(record.path, 'tree.path'),
    entries: record.entries.map((item, index) => {
      const entry = asRecord(item, `tree.entries[${index}]`)
      rejectUnknownFields(entry, ['name', 'path', 'kind', 'size_bytes'], `tree.entries[${index}]`)
      return {
        name: asString(entry.name, `tree.entries[${index}].name`),
        path: asString(entry.path, `tree.entries[${index}].path`),
        kind: asEnum(entry.kind, `tree.entries[${index}].kind`, ['file', 'directory'] as const),
        size_bytes: asNumber(entry.size_bytes, `tree.entries[${index}].size_bytes`),
      }
    }),
  }
}

export function parseCodeFileContent(value: unknown): CodeFileContent {
  const record = asRecord(value, 'file')
  rejectUnknownFields(record, ['commit', 'path', 'size_bytes', 'encoding', 'content'], 'file')
  return {
    commit: asString(record.commit, 'file.commit'),
    path: asString(record.path, 'file.path'),
    size_bytes: asNumber(record.size_bytes, 'file.size_bytes'),
    encoding: asEnum(record.encoding, 'file.encoding', ['base64'] as const),
    content: asString(record.content, 'file.content'),
  }
}

export function parseCodeSnapshotBrowser(value: unknown): CodeSnapshotBrowser {
  const record = asRecord(value, 'snapshotBrowser')
  rejectUnknownFields(record, ['snapshot_id', 'entries', 'selected_path', 'preview'], 'snapshotBrowser')
  const rawEntries = record.entries
  if (!Array.isArray(rawEntries)) throw new Error('snapshotBrowser.entries 字段格式非法')
  const entries = rawEntries.map((item, index): CodeArchiveEntry => {
    const entry = asRecord(item, `snapshotBrowser.entries[${index}]`)
    rejectUnknownFields(entry, ['path', 'name', 'kind', 'size_bytes', 'mime_type'], `snapshotBrowser.entries[${index}]`)
    return {
      path: asString(entry.path, `snapshotBrowser.entries[${index}].path`),
      name: asString(entry.name, `snapshotBrowser.entries[${index}].name`),
      kind: asEnum(entry.kind, `snapshotBrowser.entries[${index}].kind`, ['file', 'directory'] as const),
      size_bytes: asNumber(entry.size_bytes, `snapshotBrowser.entries[${index}].size_bytes`),
      mime_type: asString(entry.mime_type, `snapshotBrowser.entries[${index}].mime_type`),
    }
  })
  const rawPreview = record.preview
  let preview: CodeArchivePreview | null = null
  if (rawPreview !== null) {
    const previewRecord = asRecord(rawPreview, 'snapshotBrowser.preview')
    rejectUnknownFields(
      previewRecord,
      ['path', 'kind', 'mime_type', 'size_bytes', 'content', 'truncated'],
      'snapshotBrowser.preview',
    )
    preview = {
      path: asString(previewRecord.path, 'snapshotBrowser.preview.path'),
      kind: asEnum(previewRecord.kind, 'snapshotBrowser.preview.kind', ['text', 'binary', 'image'] as const),
      mime_type: asString(previewRecord.mime_type, 'snapshotBrowser.preview.mime_type'),
      size_bytes: asNumber(previewRecord.size_bytes, 'snapshotBrowser.preview.size_bytes'),
      content: asNullableString(previewRecord.content, 'snapshotBrowser.preview.content'),
      truncated: asBoolean(previewRecord.truncated, 'snapshotBrowser.preview.truncated'),
    }
    if (preview.kind === 'image' && (!['image/png', 'image/jpeg', 'image/gif', 'image/webp'].includes(preview.mime_type)
      || preview.truncated || !preview.content || preview.content.length > 349528
      || !/^[A-Za-z0-9+/]+={0,2}$/.test(preview.content))) throw new Error('snapshotBrowser.preview 图片格式非法')
  }
  return {
    snapshot_id: asString(record.snapshot_id, 'snapshotBrowser.snapshot_id'),
    entries,
    selected_path: asNullableString(record.selected_path, 'snapshotBrowser.selected_path'),
    preview,
  }
}
