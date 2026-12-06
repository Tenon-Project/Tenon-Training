import { workspaceErrorStatus } from './useWorkspaceApi.ts'

export function workspacePolicyFailureKey(error: unknown): string {
  const status = workspaceErrorStatus(error)
  if (status === 409) return 'training_workspace.policy.errors.conflict'
  if (status === 403) return 'training_workspace.policy.errors.forbidden'
  if (status === 404) return 'training_workspace.policy.errors.notFound'
  return 'training_workspace.policy.errors.saveFailed'
}
