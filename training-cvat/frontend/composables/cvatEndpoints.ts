const CVAT_PLUGIN_PREFIX = '/api/plugins/training-cvat'

type QueryValue = string | number | null | undefined

function segment(value: string | number): string {
  return encodeURIComponent(String(value))
}

function path(...parts: Array<string | number>): string {
  return `${CVAT_PLUGIN_PREFIX}/${parts.map(segment).join('/')}`
}

function query(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const encoded = search.toString()
  return encoded ? `?${encoded}` : ''
}

export const cvatEndpoints = {
  connections: (projectId: string): string => path('projects', projectId, 'connections'),
  connectionTest: (projectId: string, connectionId: string): string =>
    path('projects', projectId, 'connections', connectionId, 'test'),
  rotateToken: (projectId: string, connectionId: string): string =>
    path('projects', projectId, 'connections', connectionId, 'rotate-token'),
  deleteConnection: (projectId: string, connectionId: string): string =>
    path('projects', projectId, 'connections', connectionId, 'delete'),
  projects: (projectId: string, connectionId: string, page = 1): string =>
    `${path('projects', projectId, 'connections', connectionId, 'projects')}${query({ page, pageSize: 100 })}`,
  tasks: (projectId: string, connectionId: string, cvatProjectId: number, page = 1): string =>
    `${path('projects', projectId, 'connections', connectionId, 'projects', cvatProjectId, 'tasks')}${query({ page, pageSize: 100 })}`,
  imports: (projectId: string): string => path('projects', projectId, 'cvat-imports'),
  importDetail: (projectId: string, importRunId: string): string =>
    path('projects', projectId, 'cvat-imports', importRunId),
  cancelImport: (projectId: string, importRunId: string): string =>
    path('projects', projectId, 'cvat-imports', importRunId, 'cancel'),
  datasetImportSource: (projectId: string, datasetId: string, versionId: string): string =>
    path('projects', projectId, 'datasets', datasetId, 'versions', versionId, 'import-source'),
  updateDatasetImport: (projectId: string, datasetId: string, versionId: string): string =>
    path('projects', projectId, 'datasets', datasetId, 'versions', versionId, 'update-import'),
  dismissImport: (projectId: string, importRunId: string): string => path('projects', projectId, 'cvat-imports', importRunId, 'dismiss'),
  modifyImport: (projectId: string, importRunId: string): string => path('projects', projectId, 'cvat-imports', importRunId, 'modify'),
  retryImport: (projectId: string, importRunId: string): string =>
    path('projects', projectId, 'cvat-imports', importRunId, 'retry'),
}
