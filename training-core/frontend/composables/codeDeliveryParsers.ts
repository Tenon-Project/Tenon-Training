export interface CodeRepository {
  id: string
  project_id: string
  url: string
  web_url?: string
  can_open?: boolean
  managed?: boolean
  can_edit?: boolean
  can_add_files?: boolean
  credential_ref: string
  default_branch: string
  status: string
  created_at: string | null
  updated_at: string | null
}

export interface TrainingSecret {
  name: string
  host_secret_ref: string
  revoked_at: string | null
}

interface ListEnvelope {
  list: unknown[]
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

export function parseCodePlatformUnavailable(value: unknown): boolean {
  return asRecord(value, 'repositories').code_platform_unavailable === true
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
      ...(Object.prototype.hasOwnProperty.call(record, 'can_add_files') ? { can_add_files: asBoolean(record.can_add_files, `repositories[${index}].can_add_files`) } : {}),
      credential_ref: asString(record.credential_ref, `repositories[${index}].credential_ref`),
      default_branch: asString(record.default_branch, `repositories[${index}].default_branch`),
      status: asString(record.status, `repositories[${index}].status`),
      created_at: asNullableString(record.created_at, `repositories[${index}].created_at`),
      updated_at: asNullableString(record.updated_at, `repositories[${index}].updated_at`),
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
  author_kind?: 'user' | 'system'
  author_avatar?: string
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
  editable?: boolean
  kind?: string
  mode?: string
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
        ['sha', 'short_sha', 'subject', 'message', 'author_name', 'author_kind', 'author_avatar', 'committed_at'],
        `commits.list[${index}]`,
      )
      if (commit.author_kind !== undefined && commit.author_kind !== 'user' && commit.author_kind !== 'system') throw new Error('commits.author_kind 字段格式非法')
      if (commit.author_avatar !== undefined && commit.author_kind !== 'user') throw new Error('commits.author_avatar 字段格式非法')
      return {
        sha: asString(commit.sha, `commits.list[${index}].sha`),
        short_sha: asString(commit.short_sha, `commits.list[${index}].short_sha`),
        subject: asString(commit.subject, `commits.list[${index}].subject`),
        message: asString(commit.message, `commits.list[${index}].message`),
        author_name: asString(commit.author_name, `commits.list[${index}].author_name`),
        ...(commit.author_kind === 'user' || commit.author_kind === 'system' ? { author_kind: commit.author_kind } : {}),
        ...(commit.author_avatar !== undefined ? { author_avatar: asString(commit.author_avatar, `commits.list[${index}].author_avatar`) } : {}),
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

export function parseCodeTreeSearch(value: unknown) {
  const record = asRecord(value, 'tree search')
  rejectUnknownFields(record, ['commit','path','entries','query','page','truncated','next_page'], 'tree search')
  const parsed = parseCodeTreeList({commit:record.commit,path:record.path,entries:record.entries})
  const page = asNumber(record.page,'tree search.page')
  const nextPage = record.next_page === null ? null : asNumber(record.next_page,'tree search.next_page')
  const truncated = asBoolean(record.truncated,'tree search.truncated')
  if (!Number.isInteger(page) || page < 1 || page > 100 || (nextPage !== null && (!Number.isInteger(nextPage) || nextPage <= page || nextPage > 100 || !truncated)) || parsed.path !== '') throw new Error('Search page invalid')
  for (const entry of parsed.entries) {
    const parts = entry.path.split('/')
    if (parts.some(part=>!part || part === '.' || part === '..') || entry.path.includes('\\') || entry.name !== parts.at(-1)) throw new Error('Search path invalid')
  }
  return {...parsed, query:asString(record.query,'tree search.query'), page, truncated, nextPage}
}

export function parseCodeFileContent(value: unknown): CodeFileContent {
  const record = asRecord(value, 'file')
  rejectUnknownFields(record, ['commit', 'path', 'size_bytes', 'encoding', 'content', 'editable', 'kind', 'mode'], 'file')
  return {
    commit: asString(record.commit, 'file.commit'),
    path: asString(record.path, 'file.path'),
    size_bytes: asNumber(record.size_bytes, 'file.size_bytes'),
    encoding: asEnum(record.encoding, 'file.encoding', ['base64'] as const),
    content: asString(record.content, 'file.content'),
    ...(record.editable === undefined ? {} : { editable: asBoolean(record.editable, 'file.editable') }),
    ...(record.kind === undefined ? {} : { kind: asString(record.kind, 'file.kind') }),
    ...(record.mode === undefined ? {} : { mode: asString(record.mode, 'file.mode') }),
  }
}
