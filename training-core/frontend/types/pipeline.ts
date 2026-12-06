import type { ArtifactInputRule, ArtifactOutputRule } from './artifactDelivery.ts'

export type PipelineRunState = 'pending' | 'running' | 'completed' | 'failed' | 'cancelled' | string

export interface PipelineListItem {
  pipeline_id: string
  project_id: string
  name: string
  description: string
  version: number
  is_valid: boolean
  validation_error: string | null
  ready_to_run: boolean
  created_at: string | null
  updated_at: string | null
  step_count: number
  trigger_mode: 'manual'
  latest_run_state: PipelineRunState | null
  latest_run_at: string | null
  owner_name: string
}

export interface PipelineStep {
  step_id: string
  step_key: string
  name: string
  description: string
  job_spec_json: Record<string, unknown>
  retry_limit: number
  order_index: number
}

export interface PipelineGpuRequest {
  count: number
  kind: string
  vendor: string
  min_memory_gb: number
  mig_profile?: string
}

export interface PipelineJobSpec {
  env_preset_version_id?: string
  code_snapshot_id?: string | null
  dataset_version_ids?: string[]
  entrypoint?: string
  args?: string[]
  env_vars?: Record<string, string>
  secret_refs?: string[]
  working_dir?: string
  gpu_request?: PipelineGpuRequest
  node_constraint?: Record<string, unknown>
  priority?: number
  timeout_seconds?: number
  max_runtime_seconds?: number
  repro_bundle_input?: Record<string, unknown>
  retry_policy?: Record<string, unknown>
  outputs?: ArtifactOutputRule[]
  inputs?: ArtifactInputRule[]
}

export interface PipelineStepContract {
  contract_id: string
  contract_type: 'input' | 'output'
  name: string
  schema_json: Record<string, unknown>
  artifact_uri_pattern: string
  required: boolean
}

export type PipelineConditionType = 'expr' | 'always' | 'on_success' | 'on_failure'

export interface PipelineConditional {
  conditional_id: string
  from_step_id: string
  to_step_id: string
  condition_expr: string
  condition_type: PipelineConditionType
  priority: number
}

export interface PipelineValidationIssue {
  code: string
  step_key?: string
  fields?: string[]
  from_step_key?: string
  output_name?: string
}

export interface PipelineDraftPayload {
  name: string
  description: string
  steps: Array<{
    name: string
    step_key: string
    description: string
    job_spec_json: Record<string, unknown>
    retry_limit: number
    order_index: number
  }>
  edges: Array<{ from_step_key: string; to_step_key: string }>
}

export interface PipelineValidationResult {
  pipeline_id: string
  is_valid: boolean
  ready_to_run: boolean
  errors: PipelineValidationIssue[]
  warnings: PipelineValidationIssue[]
  step_count: number
  edge_count: number
}

export interface PipelineEdge {
  edge_id: string
  from_step_id: string
  to_step_id: string
}

export interface PipelineDetail extends PipelineListItem {
  steps: PipelineStep[]
  edges: PipelineEdge[]
}

export interface PipelineRunSummary {
  run_id: string
  pipeline_id: string
  project_id: string
  experiment_id: string | null
  state: PipelineRunState
  started_at: string | null
  finished_at: string | null
  created_at: string | null
}

export interface PipelineRunTrigger {
  run_id: string
  pipeline_id: string
  state: PipelineRunState
  entry_steps: string[]
  total_steps: number
  /** 入口步骤成功派发的任务 id 清单（派发失败的入口步骤不出现在其中）。 */
  dispatched_jobs: string[]
}

export interface PipelineRunReference {
  label: string
  step_name: string
}

export interface PipelineRunGpuRequest {
  count: number
  vendor: string
  min_memory_gb: number
  step_name: string
}

export interface PipelineRunInputs {
  environments: PipelineRunReference[]
  datasets: PipelineRunReference[]
  code_snapshots: PipelineRunReference[]
  secrets: PipelineRunReference[]
  entrypoints: string[]
  gpu_requests: PipelineRunGpuRequest[]
}

export interface PipelineStepRunDetail {
  step_run_id: string
  step_id: string
  step_key: string
  step_name: string
  job_id: string | null
  state: PipelineRunState
  retry_attempt: number
  retry_limit: number | null
  started_at: string | null
  finished_at: string | null
  error_message: string
  duration_seconds: number | null
}

export interface PipelineRunDetail {
  run_id: string
  pipeline_id: string
  project_id: string
  pipeline_name: string
  pipeline_version: number | null
  experiment_id: string | null
  state: PipelineRunState
  started_at: string | null
  finished_at: string | null
  created_at: string | null
  updated_at?: string | null
  triggered_by?: string
  trigger_mode?: 'manual'
  error_message?: string
  duration_seconds?: number | null
  inputs?: PipelineRunInputs
  steps: PipelineStepRunDetail[]
}

export interface PipelineLineageNode {
  id: string
  type: 'step' | 'artifact'
  step_key?: string
  name?: string
  label?: string
  order_index?: number
  retry_limit?: number
  artifact_type?: string
  object_key?: string
}

export interface PipelineLineageEdge {
  from: string
  to: string
  type: 'dependency' | 'conditional' | string
  condition_type?: string
  condition_expr?: string
  priority?: number
}

export interface PipelineLineageArtifact {
  step_id: string
  artifact_id: string
  artifact_type: string
  name: string
  size_bytes: number
  object_key: string
}

export interface PipelineLineage {
  pipeline_id: string
  project_id: string
  pipeline_name: string
  nodes: PipelineLineageNode[]
  edges: PipelineLineageEdge[]
  run_states: Record<string, { state: PipelineRunState; job_id: string | null; retry_attempt: number }>
  artifacts: PipelineLineageArtifact[]
}
