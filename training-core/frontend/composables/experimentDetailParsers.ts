import type { UserIdentitySnapshot } from '../components/UserIdentity.vue'
import type { JobDatasetVersionReference, TrainingExperimentDetailItem, TrainingJobListItem, TrainingProjectSummary } from '../types/experimentDetail.ts'
import { canonicalUuid, sameUuid } from '../utils/uuid.ts'
import { parseJobDiagnosis } from './jobDiagnosis.ts'

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid experiment payload')
  return value as Record<string, unknown>
}
function text(value: unknown, limit = 4096): string | null {
  if (value == null) return null
  if (typeof value !== 'string' || value.length > limit) throw new Error('Invalid experiment text')
  return value
}
function uuid(value: unknown): string {
  if (typeof value !== 'string' || !/^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(value)) throw new Error('Invalid experiment identifier')
  return value
}
function userId(value: unknown): string | number | null {
  if (value == null) return null
  if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) return value
  if (typeof value === 'string' && /^\d{1,20}$/.test(value)) return value
  throw new Error('Invalid user identifier')
}
function identity(value: unknown): UserIdentitySnapshot | null {
  if (value == null) return null
  const row = record(value)
  return { id: userId(row.id), username: text(row.username, 200) ?? undefined, userName: text(row.userName, 200) ?? undefined,
    real_name: text(row.real_name, 200) ?? undefined, display_name: text(row.display_name, 200) ?? undefined,
    email: text(row.email, 320) ?? undefined, avatar: text(row.avatar, 2048) ?? undefined }
}
function time(value: unknown): string | null {
  const result = text(value, 80)
  if (result && !Number.isFinite(Date.parse(result))) throw new Error('Invalid experiment timestamp')
  return result
}
function count(value: unknown): number | null {
  if (value == null) return null
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) throw new Error('Invalid experiment count')
  return value
}
export function parseExperimentDetail(value: unknown, experimentId: string): TrainingExperimentDetailItem {
  const row = record(value), id = uuid(row.id), name = text(row.name, 200)
  if (!sameUuid(id, experimentId) || !name) throw new Error('Invalid experiment scope')
  return { id, project_id: uuid(row.project_id), name, description: text(row.description), created_by_id: userId(row.created_by_id),
    created_by: identity(row.created_by), git_repo: text(row.git_repo, 500), git_commit_sha: text(row.git_commit_sha, 64),
    created_at: time(row.created_at), updated_at: time(row.updated_at), running_job_count: count(row.running_job_count) }
}
export function parseExperimentProject(value: unknown, projectId: string): TrainingProjectSummary {
  const row = record(value), id = uuid(row.id), name = text(row.name, 200)
  if (!sameUuid(id, projectId) || !name) throw new Error('Invalid experiment project')
  return { id, name }
}
const states = new Set(['queued', 'allocating', 'dispatching', 'running', 'completed', 'failed', 'cancelled', 'preempted', 'pending_approval', 'blocked_no_runner', 'pending_approval_unavailable'])
export function parseExperimentJobPage(value: unknown, experimentId: string, projectId: string, page: number): { list: TrainingJobListItem[]; maxPage: number } {
  const payload = record(value)
  if (!Array.isArray(payload.list) || payload.list.length > 200 || typeof payload.maxPage !== 'number' || !Number.isInteger(payload.maxPage)
    || payload.maxPage < 0 || payload.maxPage > 50 || payload.currentPage !== page) throw new Error('Invalid experiment pagination')
  if ((payload.maxPage === 0 && payload.list.length !== 0) || (payload.maxPage > 0 && (payload.list.length === 0 || page > payload.maxPage))
    || (page < payload.maxPage && payload.list.length !== 200)) throw new Error('Incomplete experiment pagination')
  const ids = new Set<string>()
  const list = payload.list.map(value => {
    const job = parseExperimentJob(value, projectId, experimentId)
    if (ids.has(canonicalUuid(job.id))) throw new Error('Duplicate experiment job')
    ids.add(canonicalUuid(job.id))
    return job
  })
  return { list, maxPage: payload.maxPage }
}
function datasetVersionRefs(value: unknown, ids: string[]): JobDatasetVersionReference[] {
  if (!Array.isArray(value)) return []
  const selected = new Set(ids.map(canonicalUuid))
  const seen = new Set<string>()
  const result: JobDatasetVersionReference[] = []
  for (const item of value) {
    try {
      const row = record(item), version_id = uuid(row.version_id), dataset_id = uuid(row.dataset_id)
      const key = canonicalUuid(version_id), label = text(row.label)?.trim()
      if (!selected.has(key) || seen.has(key) || !label || typeof row.archived !== 'boolean') continue
      seen.add(key)
      result.push({ version_id, dataset_id, label, archived: row.archived })
    } catch {
      // An unresolved optional reference must not create a link.
    }
  }
  return result
}
export function parseExperimentJob(value: unknown, projectId: string, experimentId?: string): TrainingJobListItem {
    const row = record(value), id = uuid(row.id), experiment_id = uuid(row.experiment_id), project_id = uuid(row.project_id)
    if ((experimentId !== undefined && !sameUuid(experiment_id, experimentId)) || !sameUuid(project_id, projectId)
      || typeof row.state !== 'string' || !states.has(row.state) || typeof row.can_archive !== 'boolean') throw new Error('Invalid experiment job scope')
    const diagnosis = parseJobDiagnosis(row)
    if (!Array.isArray(row.dataset_version_ids) || !Array.isArray(row.dataset_version_labels)) throw new Error('Invalid dataset references')
    const hours = row.estimated_gpu_hours
    if (hours != null && ((typeof hours !== 'number' && typeof hours !== 'string') || !Number.isFinite(Number(hours)) || Number(hours) < 0)) throw new Error('Invalid GPU hours')
    const name = text(row.name) || null
    const nameSource = row.name_source === 'user' || row.name_source === 'auto' ? row.name_source : null
    const experimentName = text(row.experiment_name)
    const datasetIds = row.dataset_version_ids.map(uuid)
    return { id, experiment_id, project_id, experiment_name: experimentName, state: row.state, can_archive: row.can_archive, submitted_by_user_id: userId(row.submitted_by_user_id), submitted_by: identity(row.submitted_by),
      estimated_gpu_hours: hours == null ? null : hours as string | number, submitted_at: time(row.submitted_at), started_at: time(row.started_at), finished_at: time(row.finished_at), state_changed_at: time(row.state_changed_at),
      entrypoint: text(row.entrypoint), name, name_source: nameSource, env_preset_version_id: row.env_preset_version_id == null ? null : uuid(row.env_preset_version_id), env_preset_version_label: text(row.env_preset_version_label),
      dataset_version_ids: datasetIds, dataset_version_labels: row.dataset_version_labels.map(value => text(value)),
      dataset_version_refs: datasetVersionRefs(row.dataset_version_refs, datasetIds), gpu_request: row.gpu_request, assigned_gpus: row.assigned_gpus,
      diagnosis_available: diagnosis.available, diagnosis_count: diagnosis.count, diagnosis_severity: diagnosis.severity }
}
