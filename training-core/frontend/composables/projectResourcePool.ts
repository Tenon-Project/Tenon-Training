import { sameUuid } from '../utils/uuid.ts'

export interface ProjectResourcePoolBinding { slug: string; name: string }
export interface ProjectResourcePoolOption extends ProjectResourcePoolBinding {
  cpu_architecture?: string
  has_gpu_members?: boolean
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
    const cpu_architecture = text(row.cpu_architecture ?? '', 64)
    const has_gpu_members = row.has_gpu_members !== false
    const label = [name, has_gpu_members ? 'GPU' : 'CPU', cpu_architecture].filter(Boolean).join(' · ')
    return { slug: id, name: label, cpu_architecture, has_gpu_members, enabled: row.enabled, accelerator_backend: text(row.accelerator_backend, 32), vendor: text(row.vendor, 32) }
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


export const MAX_PROJECT_RESOURCE_POOLS = 64
export function canonicalResourcePoolSlugs(value: readonly string[]): string[] {
  if (!Array.isArray(value) || value.length > MAX_PROJECT_RESOURCE_POOLS) throw new Error('Invalid project resource pool list')
  const result = value.map(item => slug(item))
  if (new Set(result).size !== result.length) throw new Error('Duplicate project resource pool')
  return result
}
export function sameResourcePoolSlugs(left: readonly string[], right: readonly string[]): boolean {
  return JSON.stringify(canonicalResourcePoolSlugs(left)) === JSON.stringify(canonicalResourcePoolSlugs(right))
}
export function projectResourcePoolBindings(project: { default_resource_pools?: ProjectResourcePoolBinding[]; default_resource_pool?: ProjectResourcePoolBinding | null } | null | undefined): ProjectResourcePoolBinding[] {
  if (!project) return []
  return Array.isArray(project.default_resource_pools) ? project.default_resource_pools : project.default_resource_pool ? [project.default_resource_pool] : []
}
export function parseProjectResourcePoolBindings(value: unknown, projectId: string, expected?: readonly string[]): ProjectResourcePoolBinding[] {
  const payload = record(value)
  if (typeof payload.id !== 'string' || !sameUuid(payload.id, projectId)) throw new Error('Invalid resource pool project')
  const raw = payload.default_resource_pools === undefined ? (payload.default_resource_pool === null ? [] : [payload.default_resource_pool]) : payload.default_resource_pools
  if (!Array.isArray(raw)) throw new Error('Invalid resource pool bindings')
  const bindings = raw.map(item => { const row=record(item); const name=text(row.name,200); if (!name) throw new Error('Invalid resource pool name'); return {slug:slug(row.slug),name} })
  const canonical = canonicalResourcePoolSlugs(bindings.map(item => item.slug))
  if (expected !== undefined && !sameResourcePoolSlugs(canonical, expected)) throw new Error('Invalid resource pool binding')
  return canonical.map(id => bindings.find(item => item.slug === id)!)
}
