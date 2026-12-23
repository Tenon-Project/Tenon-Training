import type { Workspace } from '../types/workspaceSession.ts'

export function isStartable(workspace: Workspace) {
  return ['stopped', 'dormant'].includes(workspace.state)
    // A failed stop can leave the persisted state at failed/stopped after the
    // Runtime was already removed (for example, during an Agent restart).
    // A failed stop leaves desired_state=stopped; expose only the stop retry
    // in that case so the UI cannot offer contradictory start/stop actions.
    // Failed starts remain retryable until the workspace is explicitly deleted.
    || (workspace.state === 'failed'
      && !['deleted', 'stopped'].includes(workspace.desired_state))
}
export function storageAllowsStart(workspace: Workspace) { return workspace.storage_status !== 'over_limit' }
export function isStoppable(workspace: Workspace) {
  return ['running', 'idle'].includes(workspace.state)
    || (workspace.state === 'failed' && workspace.desired_state === 'stopped')
}
export function isDeletable(workspace: Workspace) {
  return ['stopped', 'dormant', 'expired', 'error'].includes(workspace.state)
    || (workspace.state === 'failed' && workspace.desired_state === 'deleted')
}
export function canEditPolicy(workspace: Workspace) {
  return workspace.environment_managed !== true && !['expired', 'deleting', 'deleted'].includes(workspace.state)
}

export function canResizeWorkspace(workspace: Workspace) {
  return workspace.environment_managed !== true && workspace.can_resize === true && isStartable(workspace)
}
