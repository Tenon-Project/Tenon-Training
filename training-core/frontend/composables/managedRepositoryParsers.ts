export type ManagedRepositoryState = 'queued' | 'running' | 'syncing' | 'completed' | 'failed'
export interface ManagedRepositoryOperation {
  id: string
  project_id: string
  repository_id: string
  name: string
  state: ManagedRepositoryState
  error_code: string
  version: number
  attempts: number
  updated_at: string
}

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const states: readonly string[] = ['queued', 'running', 'syncing', 'completed', 'failed']
const errors = ['', 'permission_denied', 'provider_unavailable', 'provisioning_failed', 'retry_exhausted', 'project_unavailable', 'storage_limit']

function exact(value: unknown, keys: readonly string[]): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)
    || Object.keys(value).length !== keys.length || Object.keys(value).some(key => !keys.includes(key))) throw new Error('Invalid repository response')
  return value as Record<string, unknown>
}

export function parseManagedRepositoryOperation(value: unknown, projectId: string, operationId?: string): ManagedRepositoryOperation {
  const row = exact(value, ['id', 'project_id', 'repository_id', 'name', 'state', 'error_code', 'version', 'attempts', 'updated_at'])
  if (row.project_id !== projectId || typeof row.id !== 'string' || !uuid.test(row.id)
    || (operationId !== undefined && row.id !== operationId)
    || typeof row.repository_id !== 'string' || !uuid.test(row.repository_id)
    || typeof row.name !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/.test(row.name)
    || typeof row.state !== 'string' || !states.includes(row.state)
    || typeof row.error_code !== 'string' || !errors.includes(row.error_code)
    || (row.state === 'failed' ? !row.error_code : Boolean(row.error_code))
    || typeof row.attempts !== 'number' || !Number.isSafeInteger(row.attempts) || row.attempts < 0 || row.attempts > 1000
    || typeof row.updated_at !== 'string' || Number.isNaN(Date.parse(row.updated_at))
    || typeof row.version !== 'number' || !Number.isSafeInteger(row.version) || row.version < 1) throw new Error('Invalid repository operation')
  return row as unknown as ManagedRepositoryOperation
}

export function parseManagedRepositoryCapabilities(value: unknown, projectId: string): boolean {
  const row = exact(value, ['project_id', 'available'])
  if (row.project_id !== projectId || typeof row.available !== 'boolean') throw new Error('Invalid repository capabilities')
  return row.available
}

export function parseManagedRepositoryOperations(value: unknown, projectId: string, page: number): { list: ManagedRepositoryOperation[]; total: number } {
  const row = exact(value, ['project_id', 'page', 'page_size', 'total', 'list'])
  if (row.project_id !== projectId || row.page !== page || row.page_size !== 20
    || typeof row.total !== 'number' || !Number.isSafeInteger(row.total) || row.total < 0 || !Array.isArray(row.list)
    || row.list.length !== Math.min(20, Math.max(0, row.total - (page - 1) * 20))) throw new Error('Invalid repository operations')
  const list = row.list.map(value => parseManagedRepositoryOperation(value, projectId))
  if (new Set(list.map(item => item.id)).size !== list.length || list.some(item => item.state === 'completed')) throw new Error('Invalid repository operations')
  return { list, total: row.total }
}
