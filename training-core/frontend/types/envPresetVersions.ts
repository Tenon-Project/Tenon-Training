export interface EnvPresetSummary {
  id: string
  name?: string
  archived?: boolean
  kind?: 'docker' | 'venv' | string | null
  status?: 'available' | 'building' | 'failed' | 'not_built' | 'archived' | null
  other_version_status_counts?: Partial<Record<'available' | 'building' | 'failed' | 'not_built' | 'archived', number>>
}
export interface WheelhouseSummary {
  /** 构建记录 ID，用于订阅构建日志实时流。 */
  id: string
  status: string
}

export interface EnvPresetVersionItem {
  id: string
  preset_id: string
  project_id: string
  version: number
  kind: 'docker' | 'venv'
  spec_json?: Record<string, unknown> | null
  created_at?: string | null
  wheelhouse?: WheelhouseSummary | null
}
