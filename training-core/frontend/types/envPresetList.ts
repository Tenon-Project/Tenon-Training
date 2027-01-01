export type EnvPresetRuntimeStatus =
  | 'available'
  | 'building'
  | 'failed'
  | 'not_built'
  | 'archived'

export interface EnvPresetListItem {
  id: string
  project_id: string
  name: string
  archived: boolean
  status?: EnvPresetRuntimeStatus | null
  other_version_status_counts?: Partial<Record<EnvPresetRuntimeStatus, number>>
  kind?: string | null
  latest_version?: number | null
  latest_version_at?: string | null
  created_at?: string | null
  version_count?: number | null
  job_count?: number | null
  latest_cuda_version?: string | null
  latest_python_version?: string | null
  latest_docker_image?: string | null
  latest_framework?: string | null
  latest_image_source_type?: string | null
  latest_image_name?: string | null
  latest_image_tag?: string | null
  latest_description?: string | null
  latest_environment_variable_names?: string[] | null
}
