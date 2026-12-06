import { sameUuid } from '../utils/uuid.ts'

export interface ProjectResourcePoolBinding { slug: string; name: string }
export interface ProjectResourcePoolOption extends ProjectResourcePoolBinding {
  enabled: boolean
  accelerator_backend: string
  vendor: string
}
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid resource pool')
  return value as Record<string, unknown>
}
function text(value: unknown, max: number): string {
  if (typeof value !== 'string' || value.length > max) throw new Error('Invalid resource pool text')
  return value
}
function slug(value: unknown): string {
  const result = text(value, 64)
  if (!result || !/^[\p{L}\p{N}_-]+$/u.test(result)) throw new Error('Invalid resource pool slug')
  return result
}
export function parseProjectResourcePoolOptions(value: unknown): ProjectResourcePoolOption[] {
  const payload = record(value)
  if (!Array.isArray(payload.list)) throw new Error('Invalid resource pool list')
  const ids = new Set<string>()
  return payload.list.map(item => {
    const row = record(item), id = slug(row.slug), name = text(row.name, 200)
    if (!name || typeof row.enabled !== 'boolean' || ids.has(id)) throw new Error('Invalid resource pool option')
    ids.add(id)
    return { slug: id, name, enabled: row.enabled, accelerator_backend: text(row.accelerator_backend, 32), vendor: text(row.vendor, 32) }
  }).filter(item => item.enabled)
}
export function parseProjectResourcePoolBinding(value: unknown, projectId: string, selected?: string | null): ProjectResourcePoolBinding | null {
  const payload = record(value)
  if (typeof payload.id !== 'string' || !/^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(payload.id) || !sameUuid(payload.id, projectId)) throw new Error('Invalid resource pool project')
  if (payload.default_resource_pool === null && (selected === null || selected === undefined)) return null
  const pool = record(payload.default_resource_pool), id = slug(pool.slug), name = text(pool.name, 200)
  if ((selected !== undefined && id !== selected) || !name) throw new Error('Invalid resource pool binding')
  return { slug: id, name }
}
