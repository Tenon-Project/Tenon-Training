export interface RegisteredModel {
  id: string
  project_id?: string
  name: string
  description: string
  owner_user_id?: number
  owner_display_name?: string
  visibility: 'private' | 'project' | 'public'
  archived: boolean
  latest_version_number?: number | null
  latest_version?: ModelRegistryLatestVersionSummary | null
  created_at?: string | null
  updated_at?: string | null
}

export interface ModelVersion {
  id: string
  registered_model_id?: string
  project_id?: string
  version: number
  stage: string
  status: string
  description: string
  object_key: string
  source_run_id?: string
  source_job_id?: string
  source_artifact_id?: string
  source_model_version_id?: string
  lineage?: Record<string, unknown>
  created_by_user_id?: number
  created_at?: string | null
  updated_at?: string | null
  context?: ModelVersionContext
}

export type ModelMetricValue = string | number | boolean | null

export interface ModelRegistryLatestVersionSummary {
  version: number
  stage: string
  status: string
  source_run_name?: string | null
  metrics: Record<string, ModelMetricValue>
}

export interface ModelRegistrySourceRun {
  id: string
  name: string
  status: string
  framework: string
  source: string
  job_id?: string | null
  created_at?: string | null
}

export interface ModelRegistrySourceJob {
  id: string
  state: string
  experiment_id: string
  experiment_name: string
  entrypoint: string
  submitted_at?: string | null
}

export interface ModelRegistrySourceDataset {
  id: string
  dataset_id: string
  name: string
  version: string
  content_hash: string
}

export interface ModelRegistrySourceEnvironment {
  id: string
  preset_id: string
  name: string
  version: number
  kind: string
  image: string
}

export interface ModelRegistrySourceCodeSnapshot {
  id: string
  source_kind: string
  label: string
  branch: string
  ref: string
  status: string
}

export interface ModelRegistryArtifact {
  id: string
  name: string
  artifact_type: string
  size_bytes: number
  sha256: string
  content_type: string
  status: string
  created_at?: string | null
}

export interface ModelRegistryEvaluation {
  id: string
  evaluator: string
  dataset_version_id?: string | null
  metrics: Record<string, ModelMetricValue>
  status: string
  summary: string
  created_at?: string | null
}

export interface ModelVersionContext {
  source: {
    run: ModelRegistrySourceRun | null
    job: ModelRegistrySourceJob | null
    dataset: ModelRegistrySourceDataset | null
    environment: ModelRegistrySourceEnvironment | null
    code_snapshot: ModelRegistrySourceCodeSnapshot | null
  }
  artifact: ModelRegistryArtifact | null
  evaluations: ModelRegistryEvaluation[]
}

/** 可用于创建模型版本的项目内来源选项；只保存页面需要的友好字段。 */
export interface ModelRegistrySourceJobOption {
  id: string
  state: string
  experiment_id: string
  entrypoint: string
  env_preset_version_label: string
  code_snapshot_label: string
  dataset_version_labels: string[]
  submitted_at?: string | null
}

export interface ModelRegistrySourceArtifactOption {
  id: string
  name: string
  artifact_type: string
  size_bytes: number
}

export interface ModelAlias {
  id: string
  registered_model_id?: string
  project_id?: string
  alias: string
  version_id: string
  updated_by_user_id?: number
  created_at?: string | null
  updated_at?: string | null
}

export interface TensorSpec {
  name: string
  dtype?: string
  shape?: Array<number | null>
  description?: string
}

export interface ModelSignature {
  id?: string
  version_id?: string
  project_id?: string
  inputs?: TensorSpec[]
  outputs?: TensorSpec[]
  params?: Record<string, unknown>
  examples_artifact_id?: string
  created_by_user_id?: number
  created_at?: string | null
  updated_at?: string | null
}

export interface ModelCard {
  id?: string
  version_id?: string
  project_id?: string
  body_md?: string
  risks?: Array<Record<string, unknown>>
  intended_use?: Record<string, unknown>
  limitations?: Array<Record<string, unknown>>
  updated_by_user_id?: number
  created_at?: string | null
  updated_at?: string | null
}

export interface PromotionRequest {
  id: string
  version_id: string
  registered_model_id: string
  project_id?: string
  from_stage: string
  to_stage: string
  state: string
  reason: string
  requested_by_user_id: number
  approved_by_user_id?: number
  approval_id?: string
  idempotency_key?: string
  resolved_at?: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface EditableTensorSpec extends TensorSpec {
  shapeText: string
}

export interface EditableKeyValue {
  key: string
  value: string
}

export interface DownloadUrlResponse {
  download_url: string
  object_key: string
  expires_seconds: number
}
