export interface DatasetGovernanceSummary {
  schema: string
  profile: string
  quality: string
}

export interface DatasetListItem {
  id: string
  project_id: string
  name: string
  archived: boolean
  created_at?: string | null
  updated_at?: string | null
  default_branch_name: string
  latest_version_id: string
  latest_version: string
  version_count: number
  latest_file_count: number
  latest_size_bytes: number
  latest_source_uri: string
  referenced_job_count: number
  governance: DatasetGovernanceSummary
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function requiredString(value: unknown, field: string): string {
  if (typeof value !== 'string' || !value.trim()) throw new Error(`Invalid dataset field: ${field}`)
  return value
}

function optionalString(value: unknown, field: string): string | null | undefined {
  if (value === null || value === undefined) return value
  if (typeof value !== 'string') throw new Error(`Invalid dataset field: ${field}`)
  return value
}

function nonNegativeInteger(value: unknown, field: string): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) {
    throw new Error(`Invalid dataset field: ${field}`)
  }
  return value
}

function governanceSummary(value: unknown): DatasetGovernanceSummary {
  if (value === undefined || value === null) {
    return { schema: 'unavailable', profile: 'unavailable', quality: 'unconfigured' }
  }
  if (!isRecord(value)) throw new Error('Invalid dataset field: governance')
  return {
    schema: requiredString(value.schema, 'governance.schema'),
    profile: requiredString(value.profile, 'governance.profile'),
    quality: requiredString(value.quality, 'governance.quality'),
  }
}

function parseDatasetListItem(value: unknown): DatasetListItem {
  if (!isRecord(value)) throw new Error('Invalid dataset list item')
  return {
    id: requiredString(value.id, 'id'),
    project_id: requiredString(value.project_id, 'project_id'),
    name: requiredString(value.name, 'name'),
    archived: typeof value.archived === 'boolean' ? value.archived : false,
    created_at: optionalString(value.created_at, 'created_at'),
    updated_at: optionalString(value.updated_at, 'updated_at'),
    default_branch_name: typeof value.default_branch_name === 'string' ? value.default_branch_name : '',
    latest_version_id: typeof value.latest_version_id === 'string' ? value.latest_version_id : '',
    latest_version: typeof value.latest_version === 'string' ? value.latest_version : '',
    version_count: value.version_count === undefined ? 0 : nonNegativeInteger(value.version_count, 'version_count'),
    latest_file_count: value.latest_file_count === undefined ? 0 : nonNegativeInteger(value.latest_file_count, 'latest_file_count'),
    latest_size_bytes: value.latest_size_bytes === undefined ? 0 : nonNegativeInteger(value.latest_size_bytes, 'latest_size_bytes'),
    latest_source_uri: typeof value.latest_source_uri === 'string' ? value.latest_source_uri : '',
    referenced_job_count: value.referenced_job_count === undefined ? 0 : nonNegativeInteger(value.referenced_job_count, 'referenced_job_count'),
    governance: governanceSummary(value.governance),
  }
}

/** 解析数据集列表响应，避免异常对象直接进入模板形成 [object Object]。 */
export function parseDatasetListResponse(value: unknown): DatasetListItem[] {
  if (!isRecord(value) || !Array.isArray(value.list)) throw new Error('Invalid dataset list response')
  return value.list.map(parseDatasetListItem)
}
