import type { CvatConnectionSummary } from '../cvatConnectionTypes.ts'

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function uuid(value: unknown): value is string {
  return typeof value === 'string' && /^(?:[a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$/i.test(value)
}

function identity(value: string): string {
  return value.replaceAll('-', '').toLowerCase()
}

export function normalizeCvatConnectionId(value: unknown): string {
  if (!uuid(value)) throw new Error('CVAT connection identity unavailable')
  const compact = identity(value)
  return `${compact.slice(0, 8)}-${compact.slice(8, 12)}-${compact.slice(12, 16)}-${compact.slice(16, 20)}-${compact.slice(20)}`
}

function timestamp(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && Number.isFinite(Date.parse(value))
}

const fields = ['id', 'project_id', 'name', 'base_url', 'organization_slug', 'enabled', 'token_configured',
  'created_by_user_id', 'last_test_status', 'last_tested_at', 'last_test_version', 'last_test_template_count',
  'last_test_error_code', 'created_at', 'updated_at']

export function parseCvatConnection(value: unknown, projectId: string): CvatConnectionSummary {
  if (!record(value) || Object.keys(value).some(key => !fields.includes(key))
    || !uuid(projectId) || !uuid(value.id) || !uuid(value.project_id)
    || identity(value.project_id) !== identity(projectId)
    || typeof value.name !== 'string' || !value.name.trim()
    || typeof value.base_url !== 'string' || !value.base_url.trim()
    || typeof value.organization_slug !== 'string'
    || typeof value.enabled !== 'boolean' || typeof value.token_configured !== 'boolean'
    || typeof value.created_by_user_id !== 'number' || !Number.isSafeInteger(value.created_by_user_id) || value.created_by_user_id <= 0
    || (value.last_test_status !== 'never' && value.last_test_status !== 'connected' && value.last_test_status !== 'failed')
    || (value.last_tested_at !== null && !timestamp(value.last_tested_at))
    || typeof value.last_test_version !== 'string' || typeof value.last_test_error_code !== 'string'
    || typeof value.last_test_template_count !== 'number' || !Number.isSafeInteger(value.last_test_template_count) || value.last_test_template_count < 0
    || !timestamp(value.created_at) || !timestamp(value.updated_at)) {
    throw new Error('CVAT connection response unavailable')
  }
  let url: URL
  try { url = new URL(value.base_url) } catch { throw new Error('CVAT connection response unavailable') }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.hash) {
    throw new Error('CVAT connection response unavailable')
  }
  return {
    id: normalizeCvatConnectionId(value.id), project_id: normalizeCvatConnectionId(value.project_id), name: value.name, base_url: value.base_url,
    organization_slug: value.organization_slug, enabled: value.enabled, token_configured: value.token_configured,
    created_by_user_id: value.created_by_user_id, last_test_status: value.last_test_status,
    last_tested_at: value.last_tested_at, last_test_version: value.last_test_version,
    last_test_template_count: value.last_test_template_count, last_test_error_code: value.last_test_error_code,
    created_at: value.created_at, updated_at: value.updated_at,
  }
}

export function parseCvatConnectionList(value: unknown, projectId: string): CvatConnectionSummary[] {
  if (!record(value) || !Array.isArray(value.items) || Object.keys(value).some(key => key !== 'items')) {
    throw new Error('CVAT connection list response unavailable')
  }
  const items = value.items.map(item => parseCvatConnection(item, projectId))
  if (new Set(items.map(item => identity(item.id))).size !== items.length) {
    throw new Error('CVAT connection list response unavailable')
  }
  return items
}

export function parseCvatConnectionDeletion(value: unknown, connectionId: string): void {
  if (!record(value) || Object.keys(value).some(key => !['id', 'deleted'].includes(key))
    || value.deleted !== true || normalizeCvatConnectionId(value.id) !== normalizeCvatConnectionId(connectionId)) {
    throw new Error('CVAT connection deletion response unavailable')
  }
}
