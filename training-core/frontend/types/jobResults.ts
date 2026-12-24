export interface JobArtifactItem {
  id: string
  name?: string | null
  artifact_type: string
  object_key: string
  size_bytes?: number | string | null
  sha256?: string | null
  content_type?: string | null
  source?: string | null
  object_status?: 'verified' | 'missing' | 'unknown' | null
  created_at?: string | null
}

export interface JobCheckpointArtifactRef {
  id: string
  name?: string | null
  object_key?: string | null
  sha256?: string | null
  source?: string | null
  metadata?: { logical_path?: string | null } | null
}

export interface JobCheckpointItem {
  id: string
  step: number | string
  display_step?: number | null
  step_source?: 'reported' | 'filename' | 'unknown'
  metric_name?: string | null
  metric_value?: number | string | null
  retention_policy?: string | null
  is_latest?: boolean
  is_best?: boolean
  artifact?: JobCheckpointArtifactRef | null
}
