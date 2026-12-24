export interface ProjectActivityOptions { page: number; pageSize: number; sortBy: string; descending: boolean }
export function parseProjectActivityQuery(query: Record<string, unknown>, kind: 'experiments' | 'jobs'): ProjectActivityOptions {
  const integer = (value: unknown, fallback: number): number => typeof value === 'string' && /^[1-9]\d{0,8}$/.test(value) ? Number(value) : fallback
  const defaultSize = kind === 'jobs' ? 25 : 10
  const page = integer(query.page, 1), size = integer(query.pageSize, defaultSize)
  const keys = kind === 'experiments' ? ['name', 'description', 'created_by_id', 'created_at'] : ['name', 'state', 'submitted_at']
  const sortBy = typeof query.sortBy === 'string' && keys.includes(query.sortBy) ? query.sortBy : ''
  return { page, pageSize: [5, 10, 25, 50, 100, 200].includes(size) ? size : defaultSize, sortBy, descending: Boolean(sortBy && query.sortDesc === 'true') }
}
export function projectActivityQuery(options: ProjectActivityOptions, kind: 'experiments' | 'jobs' = 'experiments'): Record<string, string> {
  return {
    ...(options.page !== 1 ? { page: String(options.page) } : {}),
    ...(options.pageSize !== (kind === 'jobs' ? 25 : 10) ? { pageSize: String(options.pageSize) } : {}),
    ...(options.sortBy ? { sortBy: options.sortBy, sortDesc: String(options.descending) } : {}),
  }
}
