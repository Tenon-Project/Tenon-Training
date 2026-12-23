import type { Component } from 'vue'

export interface PluginComponentLoaderHost {
  listComponents?: (componentType: string) => Promise<unknown>
  loadComponent?: (
    pluginId: string,
    fileName: string,
    componentMeta?: Record<string, unknown>,
  ) => Promise<Component>
}

export interface PluginPageComponentMeta {
  plugin_id?: string
  pluginId?: string
  component_name?: string
  componentName?: string
  entry_file?: string
  entryFile?: string
  props?: Record<string, unknown>
  [key: string]: unknown
}

export function readComponentMeta(value: unknown): PluginPageComponentMeta | null {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return null
  const record = value as Record<string, unknown>
  const pluginId = typeof record.plugin_id === 'string'
    ? record.plugin_id.trim()
    : (typeof record.pluginId === 'string' ? record.pluginId.trim() : '')
  const componentName = typeof record.component_name === 'string'
    ? record.component_name.trim()
    : (typeof record.componentName === 'string' ? record.componentName.trim() : '')
  const entryFile = typeof record.entry_file === 'string'
    ? record.entry_file.trim()
    : (typeof record.entryFile === 'string' ? record.entryFile.trim() : '')
  if (!pluginId || !componentName || !entryFile) return null
  return { ...record, plugin_id: pluginId, component_name: componentName, entry_file: entryFile }
}

export interface DatasetImportCardItem {
  id: string
  name: string
  version: string
  provider: string
  stage: string
  status: 'active' | 'failed' | 'completed'
  progress: number | null
  updatedAt?: string
  datasetId?: string
  targetDatasetId?: string
  datasetUrl?: string
  versionId?: string
  error?: string
  detailUrl?: string
  retry?: () => Promise<void>
  edit?: DatasetImportEditSeed
  dismiss?: () => Promise<void>
  cancel?: () => Promise<void>
  busy?: boolean
}

export interface DatasetImportEditSeed {
  provider: string
  runId: string
  parameters: Record<string, string | number>
  target?: { datasetId: string; versionId: string; branchId: string; branchName?: string; bootstrapMain?: boolean }
  replaceRun?: boolean
}

export interface DatasetImportSource {
  provider: string
  provider_label?: string
  resource_label?: string
  run_id?: string
  source_url?: string
  repo_id?: string
  revision?: string
  resolved_revision?: string
  connection?: { id: string; name: string; enabled?: boolean }
  source_kind?: string
  source_id?: string | number
  source_name?: string
  template_id?: string
  template_name?: string
  imported_at?: string
  version?: string
  connection_settings_url?: string
  run_url?: string
  can_update?: boolean
  requires_branch?: boolean
  parameters?: Record<string, string | number>
}

