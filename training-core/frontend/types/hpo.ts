export interface HpoSearchSpaceSpec {
  type: string
  minval?: number
  maxval?: number
  base?: number
  vals?: Array<string | number | boolean>
  val?: unknown
}

export interface HpoExperimentOption { id: string; name: string }
export interface HpoCreatePayload {
  experiment_id: string
  name: string
  strategy: string
  objective_metric: string
  direction: string
  max_trials: number
  max_concurrent_trials: number
  search_space: Record<string, HpoSearchSpaceSpec>
  job_template: {
    entrypoint: string
    working_dir?: string
    env_preset_version_id: string
    gpu_request: { count: number; kind: 'gpu'; vendor?: string; model?: string }
  }
  asha_num_rungs: number
  asha_divisor: number
  asha_rung_interval: number
}

export interface HpoStudy {
  id: string
  project_id: string
  experiment_id: string
  name: string
  strategy: string
  objective_metric: string
  direction: string
  max_trials: number
  max_concurrent_trials: number
  max_total_gpu_hours?: string
  state: string
  search_space: Record<string, HpoSearchSpaceSpec>
  job_template: Record<string, unknown>
  asha_num_rungs: number
  asha_divisor: number
  asha_rung_interval: number
  created_by_user_id?: number
  created_at?: string | null
  updated_at?: string | null
  trial_count?: number
  completed_trial_count?: number
  best_objective_value?: string | null
  best_trial_no?: number | null
  approval_id?: string
}

export interface HpoTrial {
  id: string
  study_id: string
  project_id: string
  trial_no: number
  state: string
  params: Record<string, unknown>
  objective_value?: number | string | null
  job_id?: string
  rung?: number
  pruned?: boolean
  failure_type?: string
  failure_code?: string
  created_at?: string | null
  updated_at?: string | null
}
