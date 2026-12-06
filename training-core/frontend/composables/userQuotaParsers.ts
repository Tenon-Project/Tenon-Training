export type QuotaSourceState = 'fresh' | 'partial' | 'unavailable'

export interface UserQuotaCatalogItem {
  key: string
  user_id: number
  user_label: string
  project_id: string
  project_name: string
  project_slug: string
}

export interface UserQuotaCatalog {
  items: UserQuotaCatalogItem[]
  truncated: boolean
}

export interface QuotaAmount {
  quota: number | null
  used: number | null
  remaining: number | null
}

export interface StorageQuotaAmount {
  quota_bytes: number | null
  used_bytes: number | null
  remaining_bytes: number | null
}

export interface GpuQuotaRow {
  vendor: string
  model: string
  memory_gb: number
  free: number | null
  total: number | null
  quota: number | null
  used: number | null
  remaining: number | null
}

export interface RuntimeQuotaRow {
  type: string
  quota: number | null
  used: number | null
  remaining: number | null
}

export interface StorageQuotaRow {
  type: string
  quota_bytes: number | null
  used_bytes: number | null
  remaining_bytes: number | null
}

export interface UserQuotaOverview {
  selected: {
    user: { id: number; label: string }
    project: { id: string; name: string; slug: string }
  }
  summary: {
    gpu_cards: QuotaAmount
    runtime_instances: QuotaAmount
    training_concurrency: QuotaAmount
    workspace_concurrency: QuotaAmount
    persistent_storage: StorageQuotaAmount
  }
  gpu_quotas: GpuQuotaRow[]
  runtime_instance_quotas: RuntimeQuotaRow[]
  storage_quotas: StorageQuotaRow[]
  sources: {
    jobs: { state: QuotaSourceState }
    scheduler: { state: QuotaSourceState }
    workspace: { state: QuotaSourceState }
  }
  notes: { gpu_model_is_inventory_only: boolean }
}

type QuotaRecord = Record<string, unknown>

function record(value: unknown, label: string): QuotaRecord {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new Error(`${label} 响应格式非法`)
  }
  return value as QuotaRecord
}

function exact(value: unknown, keys: readonly string[], label: string): QuotaRecord {
  const item = record(value, label)
  const expected = new Set(keys)
  const actual = Object.keys(item)
  if (actual.length !== expected.size || actual.some(key => !expected.has(key))) {
    throw new Error(`${label} 包含未知或缺失字段`)
  }
  return item
}

function stringValue(value: unknown, label: string, allowBlank = false): string {
  if (typeof value !== 'string' || (!allowBlank && !value.trim())) {
    throw new Error(`${label} 字段格式非法`)
  }
  return value
}

function integerValue(value: unknown, label: string, allowNull = false, allowNegative = false): number | null {
  if (value === null && allowNull) return null
  if (typeof value !== 'number' || !Number.isInteger(value) || (!allowNegative && value < 0)) {
    throw new Error(`${label} 必须是整数或 null`)
  }
  return value
}

function numberValue(value: unknown, label: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    throw new Error(`${label} 必须是非负数字`)
  }
  return value
}

function uuid(value: unknown, label: string): string {
  const text = stringValue(value, label)
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(text)) {
    throw new Error(`${label} 必须是标准 UUID`)
  }
  return text
}

function parseSource(value: unknown, label: string): { state: QuotaSourceState } {
  const item = exact(value, ['state'], label)
  const state = item.state
  if (state !== 'fresh' && state !== 'partial' && state !== 'unavailable') {
    throw new Error(`${label}.state 无效`)
  }
  return { state }
}

function parseAmount(value: unknown, label: string): QuotaAmount {
  const item = exact(value, ['quota', 'used', 'remaining'], label)
  return {
    quota: integerValue(item.quota, `${label}.quota`, true),
    used: integerValue(item.used, `${label}.used`, true),
    remaining: integerValue(item.remaining, `${label}.remaining`, true, true),
  }
}

function parseStorageAmount(value: unknown, label: string): StorageQuotaAmount {
  const item = exact(value, ['quota_bytes', 'used_bytes', 'remaining_bytes'], label)
  return {
    quota_bytes: integerValue(item.quota_bytes, `${label}.quota_bytes`, true),
    used_bytes: integerValue(item.used_bytes, `${label}.used_bytes`, true),
    remaining_bytes: integerValue(item.remaining_bytes, `${label}.remaining_bytes`, true, true),
  }
}

export function parseUserQuotaCatalog(value: unknown): UserQuotaCatalog {
  const root = exact(value, ['items', 'truncated'], '用户额度目录')
  if (!Array.isArray(root.items) || typeof root.truncated !== 'boolean') {
    throw new Error('用户额度目录格式非法')
  }
  const items = root.items.map((raw, index) => {
    const item = exact(raw, ['key', 'user_id', 'user_label', 'project_id', 'project_name', 'project_slug'], `用户额度目录[${index}]`)
    const userId = integerValue(item.user_id, `用户额度目录[${index}].user_id`)
    if (userId === null) throw new Error(`用户额度目录[${index}].user_id 无效`)
    return {
      key: stringValue(item.key, `用户额度目录[${index}].key`),
      user_id: userId,
      user_label: stringValue(item.user_label, `用户额度目录[${index}].user_label`),
      project_id: uuid(item.project_id, `用户额度目录[${index}].project_id`),
      project_name: stringValue(item.project_name, `用户额度目录[${index}].project_name`),
      project_slug: stringValue(item.project_slug, `用户额度目录[${index}].project_slug`, true),
    }
  })
  return { items, truncated: root.truncated }
}

function parseGpuRow(value: unknown, index: number): GpuQuotaRow {
  const label = `GPU额度[${index}]`
  const item = exact(value, ['vendor', 'model', 'memory_gb', 'free', 'total', 'quota', 'used', 'remaining'], label)
  return {
    vendor: stringValue(item.vendor, `${label}.vendor`, true),
    model: stringValue(item.model, `${label}.model`, true),
    memory_gb: numberValue(item.memory_gb, `${label}.memory_gb`),
    free: integerValue(item.free, `${label}.free`, true),
    total: integerValue(item.total, `${label}.total`, true),
    quota: integerValue(item.quota, `${label}.quota`, true),
    used: integerValue(item.used, `${label}.used`, true),
    remaining: integerValue(item.remaining, `${label}.remaining`, true, true),
  }
}

function parseRuntimeRow(value: unknown, index: number): RuntimeQuotaRow {
  const label = `Runtime额度[${index}]`
  const item = exact(value, ['type', 'quota', 'used', 'remaining'], label)
  return {
    type: stringValue(item.type, `${label}.type`),
    quota: integerValue(item.quota, `${label}.quota`, true),
    used: integerValue(item.used, `${label}.used`, true),
    remaining: integerValue(item.remaining, `${label}.remaining`, true, true),
  }
}

function parseStorageRow(value: unknown, index: number): StorageQuotaRow {
  const label = `存储额度[${index}]`
  const item = exact(value, ['type', 'quota_bytes', 'used_bytes', 'remaining_bytes'], label)
  return {
    type: stringValue(item.type, `${label}.type`),
    quota_bytes: integerValue(item.quota_bytes, `${label}.quota_bytes`, true),
    used_bytes: integerValue(item.used_bytes, `${label}.used_bytes`, true),
    remaining_bytes: integerValue(item.remaining_bytes, `${label}.remaining_bytes`, true, true),
  }
}

export function parseUserQuotaOverview(value: unknown): UserQuotaOverview {
  const root = exact(value, ['selected', 'summary', 'gpu_quotas', 'runtime_instance_quotas', 'storage_quotas', 'sources', 'notes'], '用户额度快照')
  const selected = exact(root.selected, ['user', 'project'], '用户额度快照.selected')
  const selectedUser = exact(selected.user, ['id', 'label'], '用户额度快照.selected.user')
  const selectedProject = exact(selected.project, ['id', 'name', 'slug'], '用户额度快照.selected.project')
  const userId = integerValue(selectedUser.id, '用户额度快照.selected.user.id')
  if (userId === null) throw new Error('用户额度快照.selected.user.id 无效')
  const summary = exact(root.summary, ['gpu_cards', 'runtime_instances', 'training_concurrency', 'workspace_concurrency', 'persistent_storage'], '用户额度快照.summary')
  const sources = exact(root.sources, ['jobs', 'scheduler', 'workspace'], '用户额度快照.sources')
  const notes = exact(root.notes, ['gpu_model_is_inventory_only'], '用户额度快照.notes')
  if (typeof notes.gpu_model_is_inventory_only !== 'boolean') throw new Error('GPU 型号说明格式非法')
  if (!Array.isArray(root.gpu_quotas) || !Array.isArray(root.runtime_instance_quotas) || !Array.isArray(root.storage_quotas)) {
    throw new Error('用户额度明细格式非法')
  }
  return {
    selected: {
      user: { id: userId, label: stringValue(selectedUser.label, '用户额度快照.selected.user.label') },
      project: {
        id: uuid(selectedProject.id, '用户额度快照.selected.project.id'),
        name: stringValue(selectedProject.name, '用户额度快照.selected.project.name'),
        slug: stringValue(selectedProject.slug, '用户额度快照.selected.project.slug', true),
      },
    },
    summary: {
      gpu_cards: parseAmount(summary.gpu_cards, '用户额度快照.summary.gpu_cards'),
      runtime_instances: parseAmount(summary.runtime_instances, '用户额度快照.summary.runtime_instances'),
      training_concurrency: parseAmount(summary.training_concurrency, '用户额度快照.summary.training_concurrency'),
      workspace_concurrency: parseAmount(summary.workspace_concurrency, '用户额度快照.summary.workspace_concurrency'),
      persistent_storage: parseStorageAmount(summary.persistent_storage, '用户额度快照.summary.persistent_storage'),
    },
    gpu_quotas: root.gpu_quotas.map(parseGpuRow),
    runtime_instance_quotas: root.runtime_instance_quotas.map(parseRuntimeRow),
    storage_quotas: root.storage_quotas.map(parseStorageRow),
    sources: {
      jobs: parseSource(sources.jobs, '用户额度快照.sources.jobs'),
      scheduler: parseSource(sources.scheduler, '用户额度快照.sources.scheduler'),
      workspace: parseSource(sources.workspace, '用户额度快照.sources.workspace'),
    },
    notes: { gpu_model_is_inventory_only: notes.gpu_model_is_inventory_only },
  }
}
