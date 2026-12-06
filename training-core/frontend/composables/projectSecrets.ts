import { canonicalUuid, sameUuid } from '../utils/uuid.ts'
export interface ProjectSecretMetadata {
  id: string; project_id: string; name: string; description: string; host_secret_ref: string
  expires_at: string | null; revoked_at: string | null; last_used_at: string | null; created_at: string; updated_at: string; version: number
}
export interface ProjectSecretForm { name: string; value: string; description: string; expires_at?: string | null }
const uuid = (value: unknown): value is string => typeof value === 'string' && /^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(value)
function record(value: unknown): Record<string, unknown> { if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid secret metadata'); return value as Record<string, unknown> }
function text(value: unknown, maximum: number): string { if (typeof value !== 'string' || value.length > maximum) throw new Error('Invalid secret metadata text'); return value }
function date(value: unknown): string | null { if (value === null) return null; const result = text(value, 80); if (!Number.isFinite(Date.parse(result))) throw new Error('Invalid secret metadata date'); return result }
export const secretNameValid = (value: unknown) => typeof value === 'string' && /^[A-Za-z0-9_.-]{1,160}$/.test(value.trim())
export const secretValueValid = (value: unknown) => typeof value === 'string' && Boolean(value.trim()) && value.length <= 65536
  && !/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(value)
  && new TextEncoder().encode(value).byteLength <= 65536
export function projectSecretForm(value: ProjectSecretForm): ProjectSecretForm {
  if (!secretNameValid(value.name) || !secretValueValid(value.value) || typeof value.description !== 'string' || value.description.length > 500) throw new Error('Invalid secret form')
  const payload: ProjectSecretForm = { name: value.name.trim(), value: value.value, description: value.description.trim() }
  if (typeof value.expires_at === 'string' && value.expires_at.trim()) {
    if (!Number.isFinite(Date.parse(value.expires_at))) throw new Error('Invalid secret expires_at')
    payload.expires_at = value.expires_at.trim()
  }
  return payload
}
export function parseProjectSecret(value: unknown, projectId: string): ProjectSecretMetadata {
  const row = record(value)
  const keys = ['id', 'project_id', 'name', 'description', 'host_secret_ref', 'masked_value', 'metadata', 'expires_at', 'revoked_at', 'last_used_at', 'created_by_id', 'updated_by_id', 'created_at', 'updated_at', 'version']
  if (Object.keys(row).some(key => !keys.includes(key)) || !uuid(row.id) || !uuid(row.project_id) || !sameUuid(row.project_id, projectId) || !secretNameValid(row.name)
    || typeof row.version !== 'number' || !Number.isSafeInteger(row.version) || row.version < 0) throw new Error('Invalid secret metadata scope')
  if ([row.created_by_id, row.updated_by_id].some(id => typeof id !== 'number' || !Number.isSafeInteger(id) || id < 0)) throw new Error('Invalid secret actor')
  record(row.metadata); text(row.masked_value, 120)
  const reference = text(row.host_secret_ref, 2048), prefix = 'plugin-secret://training-core/project-', separator = reference.indexOf('/', prefix.length)
  const namespace = reference.slice(prefix.length, separator), key = reference.slice(separator + 1)
  if (!reference.startsWith(prefix) || separator < prefix.length || !uuid(namespace) || !sameUuid(namespace, projectId) || (key !== row.name && !/^rotation-[a-f\d]{64}$/.test(key))) throw new Error('Invalid secret reference scope')
  const createdAt = date(row.created_at), updatedAt = date(row.updated_at)
  if (!createdAt || !updatedAt) throw new Error('Missing secret dates')
  return { id: row.id, project_id: row.project_id, name: row.name as string, description: text(row.description, 500), host_secret_ref: reference,
    expires_at: date(row.expires_at), revoked_at: date(row.revoked_at), last_used_at: date(row.last_used_at), created_at: createdAt, updated_at: updatedAt, version: row.version }
}
export function parseProjectSecrets(value: unknown, projectId: string): ProjectSecretMetadata[] {
  const payload = record(value)
  if (!Array.isArray(payload.list)) throw new Error('Invalid secret collection')
  const ids = new Set<string>(), names = new Set<string>()
  return payload.list.map(value => { const row = parseProjectSecret(value, projectId); if (ids.has(canonicalUuid(row.id)) || names.has(row.name)) throw new Error('Duplicate secret metadata'); ids.add(canonicalUuid(row.id)); names.add(row.name); return row })
}
export function parseSecretDeletion(value: unknown, id: string): void {
  const row = record(value)
  if (typeof row.deleted !== 'boolean' || !uuid(row.secret_id) || !sameUuid(row.secret_id, id)) throw new Error('Invalid secret deletion')
}
