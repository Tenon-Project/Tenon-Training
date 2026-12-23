import type { AdminWorkspaceCatalog, WorkspaceOperation, WorkspaceOperationResult, WorkspaceTrafficSummary } from '../types/workspaceSession.ts'
import type { WorkspaceDiagnostics } from '../types/workspaceDiagnostics.ts'
import { sameWorkspaceUuid, workspaceUuid } from './workspaceUuid.ts'

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid session detail response')
  return value as Record<string, unknown>
}

function text(value: unknown): string {
  if (typeof value !== 'string') throw new Error('Invalid session detail text')
  return value
}

function count(value: unknown): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) throw new Error('Invalid session detail count')
  return value
}

function date(value: unknown): string | null {
  if (value === null) return null
  const result = text(value)
  if (!Number.isFinite(Date.parse(result))) throw new Error('Invalid session detail date')
  return result
}

function identity(value: unknown): string {
  const result = workspaceUuid(value)
  if (!result) throw new Error('Invalid session detail identity')
  return result
}

function operationResult(value: unknown): WorkspaceOperationResult {
  const raw = record(value)
  const result: WorkspaceOperationResult = {}
  if (raw.job_id !== undefined) result.job_id = identity(raw.job_id)
  if (raw.job_state !== undefined) result.job_state = text(raw.job_state)
  if (raw.reason !== undefined) result.reason = text(raw.reason)
  if (raw.forced_with_unsaved_risk !== undefined) {
    if (typeof raw.forced_with_unsaved_risk !== 'boolean') throw new Error('Invalid session operation risk')
    result.forced_with_unsaved_risk = raw.forced_with_unsaved_risk
  }
  return result
}

function parseOperation(value: unknown, workspaceId: string): WorkspaceOperation {
  const raw = record(value)
  if (!sameWorkspaceUuid(raw.workspace_id, workspaceId)) throw new Error('Session operation scope differs')
  return {
    id: identity(raw.id), workspace_id: identity(raw.workspace_id), actor_user_id: count(raw.actor_user_id),
    kind: text(raw.kind), state: text(raw.state), attempts: count(raw.attempts),
    error_code: text(raw.error_code), error_message: text(raw.error_message), result: operationResult(raw.result),
    started_at: date(raw.started_at), completed_at: date(raw.completed_at),
    created_at: date(raw.created_at) ?? invalidDate(), updated_at: date(raw.updated_at) ?? invalidDate(),
  }
}

function invalidDate(): never { throw new Error('Missing session operation date') }

export function parseWorkspaceOperations(value: unknown, workspaceId: string): WorkspaceOperation[] {
  const raw = record(value)
  if (!Array.isArray(raw.items) || raw.items.length > 20) throw new Error('Invalid session operations response')
  return raw.items.map(item => parseOperation(item, workspaceId))
}

export function parseWorkspaceTraffic(value: unknown, workspaceId: string): WorkspaceTrafficSummary {
  const raw = record(value)
  if (!sameWorkspaceUuid(raw.workspace_id, workspaceId)) throw new Error('Session traffic scope differs')
  return {
    workspace_id: identity(raw.workspace_id), window_count: count(raw.window_count),
    ingress_bytes: count(raw.ingress_bytes), egress_bytes: count(raw.egress_bytes),
    peak_connections: count(raw.peak_connections), active_milliseconds: count(raw.active_milliseconds),
    rate_limit_events: count(raw.rate_limit_events), backpressure_milliseconds: count(raw.backpressure_milliseconds),
    abnormal_disconnects: count(raw.abnormal_disconnects),
  }
}

function isDiagnostics(value: unknown, projectId: string, workspaceId: string): value is WorkspaceDiagnostics {
  const raw = record(value)
  const workspace = record(raw.workspace)
  const runtime = record(raw.runtime)
  if (!sameWorkspaceUuid(workspace.id, workspaceId) || !sameWorkspaceUuid(workspace.project_id, projectId)) return false
  for (const field of ['name', 'state', 'desired_state', 'updated_at']) text(workspace[field])
  for (const field of ['version', 'owner_user_id', 'storage_logical_bytes', 'storage_physical_bytes', 'storage_inodes',
    'storage_usage_generation', 'disk_quota_bytes', 'disk_quota_inodes', 'unsaved_file_count', 'git_change_count',
    'active_terminal_count', 'active_task_count']) count(workspace[field])
  for (const field of ['last_activity_at', 'last_started_at', 'idle_deadline', 'max_run_deadline',
    'storage_measured_at', 'runtime_status_at']) date(workspace[field])
  if (!['unknown', 'within_limit', 'warning', 'over_limit'].includes(text(workspace.storage_status))
    || !['unknown', 'fresh', 'stale'].includes(text(workspace.storage_freshness))
    || !['unknown', 'clean', 'dirty'].includes(text(workspace.dirty_state))
    || typeof workspace.debug_active !== 'boolean') return false
  if (workspace.idle_timeout_seconds !== undefined) count(workspace.idle_timeout_seconds)
  if (workspace.owner_name !== undefined) text(workspace.owner_name)
  if (workspace.owner_email !== undefined) text(workspace.owner_email)
  for (const field of ['pool_name', 'target_kind', 'binding_state']) text(runtime[field])
  if (typeof runtime.placement_available !== 'boolean') return false
  date(runtime.synced_at)
  parseWorkspaceTraffic(raw.traffic, workspaceId)
  if (raw.latest_operation !== null) parseOperation(raw.latest_operation, workspaceId)
  return true
}

function isCatalog(value: unknown): value is AdminWorkspaceCatalog {
  const raw = record(value)
  if (!Array.isArray(raw.projects) || !Array.isArray(raw.templates) || !Array.isArray(raw.runtime_pools) || !Array.isArray(raw.items)) return false
  const projects = new Set<string>()
  for (const value of raw.projects) {
    const project = record(value)
    projects.add(identity(project.id))
    text(project.name)
  }
  for (const value of raw.templates) {
    const template = record(value)
    identity(template.id); text(template.name); count(template.version); text(template.rollout_state)
    if (!Array.isArray(template.architectures)) return false
    template.architectures.forEach(text)
  }
  for (const value of raw.runtime_pools) {
    const pool = record(value)
    identity(pool.id)
    for (const field of ['name', 'target_kind', 'storage_mode', 'health']) text(pool[field])
    if (!Array.isArray(pool.architectures) || typeof pool.available !== 'boolean' || typeof pool.draining !== 'boolean') return false
    pool.architectures.forEach(text)
  }
  for (const value of raw.items) {
    const workspace = record(value)
    identity(workspace.id)
    if (!projects.has(identity(workspace.project_id))) return false
    identity(workspace.runtime_pool_id); identity(workspace.runtime_template_version_id)
    for (const field of ['name', 'project_name', 'state', 'desired_state', 'resource_class', 'updated_at',
      'storage_status', 'storage_freshness', 'dirty_state']) text(workspace[field])
    for (const field of ['version', 'owner_user_id', 'storage_logical_bytes', 'storage_physical_bytes', 'storage_inodes',
      'storage_usage_generation', 'disk_quota_bytes', 'disk_quota_inodes', 'unsaved_file_count', 'git_change_count',
      'active_terminal_count', 'active_task_count']) count(workspace[field])
    for (const field of ['last_activity_at', 'last_started_at', 'idle_deadline', 'max_run_deadline',
      'storage_measured_at', 'runtime_status_at']) date(workspace[field])
    if (typeof workspace.debug_active !== 'boolean') return false
    if (workspace.environment_managed !== undefined && typeof workspace.environment_managed !== 'boolean') return false
    if (workspace.storage_recovery_mode !== undefined && typeof workspace.storage_recovery_mode !== 'boolean') return false
    if (workspace.desired_disk_bytes !== undefined && workspace.desired_disk_bytes !== null) count(workspace.desired_disk_bytes)
    if (!['unknown', 'within_limit', 'warning', 'over_limit'].includes(text(workspace.storage_status))
      || !['unknown', 'fresh', 'stale'].includes(text(workspace.storage_freshness))
      || !['unknown', 'clean', 'dirty'].includes(text(workspace.dirty_state))) return false
  }
  return true
}

export function parseWorkspaceCatalog(value: unknown): AdminWorkspaceCatalog {
  if (!isCatalog(value)) throw new Error('Invalid editor session catalog')
  return value
}

export function parseWorkspaceDiagnostics(value: unknown, projectId: string, workspaceId: string): WorkspaceDiagnostics {
  if (!isDiagnostics(value, projectId, workspaceId)) throw new Error('Invalid session diagnostics response')
  return value
}
