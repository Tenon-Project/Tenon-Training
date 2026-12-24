import { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'

export interface ProjectDeletionResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
  reason?: string
}

export interface ProjectDeletionPreview {
  project_id: string
  project_name: string
  groups: { key: string; count: number; items: { id: string; name: string }[]; remaining: number; unknown?: boolean }[]
  storage: { logical_bytes: string; reserved_bytes: string; allocated_bytes: string; observed_physical_bytes: string | null; physical_release_known: boolean; workspace_count: number; scope_confirmed?: boolean; unallocated_usage_bytes?: string; uncertain_usage_bytes?: string }
  blockers: string[]
  preview_token: string | null
  expires_in_seconds: number
  resume_approval_id?: string
}

export interface ProjectDeletionSubmission { preview_token: string; approval_token?: string }

export const activeProjectDeletionStates = ['pending_approval', 'awaiting_execution', 'reclaiming']
export function approvedProjectDeletion(result: ProjectDeletionResult | null): boolean {
  return result?.deleted === true || ['awaiting_execution', 'reclaiming'].includes(result?.state || '')
}

export function useProjectDeletion() {
  const { apiCall, confirmPendingApproval } = useTrainingApi()
  const retry = new Map<string, string>()

  async function submit(projectId: string, payload: ProjectDeletionSubmission) {
    if (!payload?.preview_token) throw new Error('Missing deletion preview token')
    return apiCall<ProjectDeletionResult>(c => c.post<ProjectDeletionResult>(trainingEndpoints.projects.delete(projectId), {
      ...payload,
      ...(payload.approval_token ? {} : retry.has(projectId) ? { approval_token: retry.get(projectId) } : {}),
    }), { silent: true })
  }

  async function resolve(projectId: string, result: ProjectDeletionResult | null, current: () => boolean): Promise<ProjectDeletionResult | null> {
    if (!result || !current()) return null
    if (approvedProjectDeletion(result)) { retry.delete(projectId); return result }
    if (['failed', 'denied', 'expired'].includes(result.state || '') && result.approval_id) retry.set(projectId, 'retry-delete:' + result.approval_id)
    if (result.state !== 'pending_approval' || !result.approval_id || !confirmPendingApproval) return result
    const id = String(result.approval_id)
    let finished = false
    const progress = async () => {
      while (!finished && current()) {
        try {
          const next = await apiCall<ProjectDeletionResult>(c => c.get<ProjectDeletionResult>(trainingEndpoints.projects.deleteStatus(projectId, id)), { silent: true })
          if (approvedProjectDeletion(next) || ['failed', 'denied', 'expired'].includes(next?.state || '')) return next
        } catch { /* The durable server state remains authoritative. */ }
        if (finished || !current()) break
        await new Promise(resolve => setTimeout(resolve, 1000))
      }
      return null
    }
    const confirmation = Promise.resolve(confirmPendingApproval(id, () => {})).catch(() => 'unavailable' as const)
    const first = await Promise.race([
      progress().then(next => ({ next })),
      confirmation.then(outcome => ({ outcome })),
    ])
    finished = true
    if (!current()) return null
    if ('next' in first && first.next) {
      if (approvedProjectDeletion(first.next)) retry.delete(projectId)
      else retry.set(projectId, 'retry-delete:' + id)
      return first.next
    }
    if ('outcome' in first) {
      if (first.outcome === 'succeeded') { retry.delete(projectId); return { state: 'awaiting_execution', approval_id: id } }
      if (first.outcome === 'cancelled') { retry.set(projectId, 'retry-delete:' + id); return { state: 'expired', approval_id: id } }
      if (first.outcome === 'unavailable') return { state: 'pending_approval_unavailable', approval_id: id }
      // A pending/failed confirmation outcome alone cannot tell whether a multi-party request is approved.
      try {
        const next = await apiCall<ProjectDeletionResult>(c => c.get<ProjectDeletionResult>(trainingEndpoints.projects.deleteStatus(projectId, id)), { silent: true })
        if (next) return next
      } catch { /* Retain the pending request for the list's next refresh. */ }
    }
    return result
  }
  return { submit, resolve }
}
