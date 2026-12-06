import { projectAlertTypes } from './projectNotificationPreferences.ts'
import { sameUuid } from '../utils/uuid.ts'
export interface ProjectWebhook {
  id: string; project_id: string; name: string; url: string; events: string[]; enabled: boolean
  created_by_id: number; created_at: string | null; updated_at: string | null
  last_delivered_at: string | null; last_error: string; failure_count: number; dlq_at: string | null
}
export interface ProjectWebhookForm { name: string; url: string; events: string[]; enabled: boolean }
const uuid = (value: unknown): value is string => typeof value === 'string' && /^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(value)
function record(value: unknown): Record<string, unknown> { if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid webhook'); return value as Record<string, unknown> }
function text(value: unknown, maximum: number): string { if (typeof value !== 'string' || value.length > maximum) throw new Error('Invalid webhook text'); return value }
function timestamp(value: unknown): string | null { if (value === null) return null; const result = text(value, 80); if (!Number.isFinite(Date.parse(result))) throw new Error('Invalid webhook timestamp'); return result }
export function webhookUrlValid(value: unknown): boolean {
  if (typeof value !== 'string' || !value || value.length > 1000) return false
  try { const url = new URL(value); return url.protocol === 'https:' && !url.username && !url.password && Boolean(url.hostname) } catch { return false }
}
export function webhookForm(value: ProjectWebhookForm): ProjectWebhookForm {
  if (typeof value.enabled !== 'boolean' || !webhookUrlValid(value.url) || typeof value.name !== 'string' || !value.name.trim() || value.name.length > 120
    || !Array.isArray(value.events) || value.events.length > 32 || new Set(value.events).size !== value.events.length
    || value.events.some(item => !projectAlertTypes.some(entry => entry[1] === item))) throw new Error('Invalid webhook form')
  return { name: value.name.trim(), url: value.url.trim(), events: [...value.events], enabled: value.enabled }
}
export function parseProjectWebhook(value: unknown, projectId: string): ProjectWebhook {
  const row = record(value)
  if (!uuid(row.id) || !uuid(row.project_id) || !sameUuid(row.project_id, projectId)
    || typeof row.created_by_id !== 'number' || !Number.isSafeInteger(row.created_by_id) || row.created_by_id <= 0
    || typeof row.failure_count !== 'number' || !Number.isSafeInteger(row.failure_count) || row.failure_count < 0) throw new Error('Invalid webhook scope')
  const form = webhookForm({ name: text(row.name, 120), url: text(row.url, 1000), events: row.events as string[], enabled: row.enabled as boolean })
  return { ...form, id: row.id, project_id: row.project_id, created_by_id: row.created_by_id,
    created_at: timestamp(row.created_at), updated_at: timestamp(row.updated_at), last_delivered_at: timestamp(row.last_delivered_at), last_error: text(row.last_error, 12000), failure_count: row.failure_count, dlq_at: timestamp(row.dlq_at) }
}
export function parseProjectWebhooks(value: unknown, projectId: string): ProjectWebhook[] {
  const payload = record(value)
  if (!Array.isArray(payload.list)) throw new Error('Invalid webhook list')
  const ids = new Set<string>()
  return payload.list.map(value => { const row = parseProjectWebhook(value, projectId), id = row.id.replaceAll('-', '').toLowerCase(); if (ids.has(id)) throw new Error('Duplicate webhook'); ids.add(id); return row })
}
export function parseWebhookDeletion(value: unknown, id: string): void {
  const row = record(value)
  if (typeof row.deleted !== 'boolean' || !uuid(row.webhook_id) || !sameUuid(row.webhook_id, id)) throw new Error('Invalid webhook deletion')
}
