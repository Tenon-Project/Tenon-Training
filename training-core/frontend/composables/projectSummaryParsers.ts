import type { UserIdentitySnapshot } from '../components/UserIdentity.vue'
import { parseCodeRepositoryList } from './codeDeliveryParsers.ts'
import { canonicalUuid, sameUuid } from '../utils/uuid.ts'

export type ProjectActivityStatus = 'idle' | 'running' | 'error'

export function parseProjectActivityStatus(value: unknown): ProjectActivityStatus | null {
  return value === 'idle' || value === 'running' || value === 'error' ? value : null
}

export function projectActivityStatusLabel(status: ProjectActivityStatus | null, t: (key: string, fallback: string) => string): string {
  if (status === 'idle') return t('training_core.projects.status.idle', '空闲中')
  if (status === 'running') return t('training_core.projects.status.running', '运行中')
  if (status === 'error') return t('training_core.projects.status.error', '错误')
  return t('training_core.jobStates.unknown', '未知状态')
}

export interface ProjectJobStatusCounts { running: number; queued: number; completed: number; error: number }

export function parseProjectJobStatusCounts(value: unknown): ProjectJobStatusCounts | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const row = value as Record<string, unknown>
  const { running, queued, completed, error } = row
  const count = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
  if (!count(running) || !count(queued) || !count(completed) || !count(error)) return null
  return { running, queued, completed, error }
}

export interface ProjectMemberPreview {
  user_id: number
  username: string
  user: UserIdentitySnapshot | null
  role: string
  joined_at: string | null
}
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid project summary')
  return value as Record<string, unknown>
}
function text(value: unknown, max = 200): string {
  if (typeof value !== 'string' || value.length > max) throw new Error('Invalid summary text')
  return value
}
function timestamp(value: unknown): string | null {
  if (value === null) return null
  const result = text(value, 80)
  if (!Number.isFinite(Date.parse(result))) throw new Error('Invalid summary timestamp')
  return result
}
function uuid(value: string): boolean { return /^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(value) }
function collection<T extends { id: string; project_id: string }>(rows: T[], projectId: string): T[] {
  const ids = new Set<string>()
  for (const item of rows) {
    if (!uuid(item.id) || !uuid(item.project_id) || !sameUuid(item.project_id, projectId) || ids.has(canonicalUuid(item.id))) throw new Error('Invalid summary resource scope')
    ids.add(canonicalUuid(item.id))
  }
  return rows
}
export function parseProjectRepositories(repositories: unknown, projectId: string) {
  return collection(parseCodeRepositoryList(repositories), projectId)
}
export function parseProjectMembers(value: unknown): ProjectMemberPreview[] {
  const payload = record(value)
  if (!Array.isArray(payload.list)) throw new Error('Invalid members list')
  const users = new Set<number>()
  return payload.list.map(value => {
    const item = record(value), id = item.user_id
    if (typeof id !== 'number' || !Number.isSafeInteger(id) || id <= 0 || users.has(id)) throw new Error('Invalid member identifier')
    users.add(id)
    const role = text(item.role)
    if (!['owner', 'admin', 'developer', 'viewer'].includes(role)) throw new Error('Invalid member role')
    const username = text(item.username)
    let user: UserIdentitySnapshot | null = null
    if (item.user !== null && item.user !== undefined) {
      const identity = record(item.user)
      if (identity.id !== id) throw new Error('Invalid member identity scope')
      user = { id, username: identity.username === undefined ? username : (text(identity.username) || username),
        real_name: identity.real_name === undefined ? undefined : text(identity.real_name),
        display_name: identity.display_name === undefined ? undefined : text(identity.display_name),
        email: identity.email === undefined ? undefined : text(identity.email, 320), avatar: identity.avatar === undefined ? undefined : text(identity.avatar, 2048) }
    } else {
      user = { id, username }
    }
    return { user_id: id, username, user, role, joined_at: timestamp(item.joined_at) }
  })
}
