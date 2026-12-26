import type { UserIdentitySnapshot } from '../components/UserIdentity.vue'

export interface TrainingExperimentDetailItem {
  id: string
  project_id: string
  name: string
  description: string | null
  created_by_id: number | string | null
  created_by: UserIdentitySnapshot | null
  git_repo: string | null
  git_commit_sha: string | null
  created_at: string | null
  updated_at: string | null
  /** 列表响应中的未归档在途任务数量；无任务或未授权读取任务时缺省为空。 */
  running_job_count?: number | null
}
export interface TrainingProjectSummary { id: string; name: string }
export interface JobDatasetVersionReference {
  version_id: string
  dataset_id: string
  label: string
  archived: boolean
}
export interface TrainingJobListItem {
  id: string
  project_id: string
  experiment_id: string
  experiment_name?: string | null
  state: string
  can_archive: boolean
  submitted_by_user_id: number | string | null
  submitted_by: UserIdentitySnapshot | null
  estimated_gpu_hours: string | number | null
  submitted_at: string | null
  started_at: string | null
  finished_at: string | null
  state_changed_at: string | null
  entrypoint: string | null
  /** 用户可见任务名；无名称的历史任务为 null。 */
  name?: string | null
  /** 名称来源：user 为用户手填，auto 为占位或 AI 生成。 */
  name_source?: 'user' | 'auto' | null
  env_preset_version_id: string | null
  env_preset_version_label: string | null
  dataset_version_ids: string[]
  dataset_version_labels: Array<string | null>
  dataset_version_refs?: JobDatasetVersionReference[]
  gpu_request: unknown
  assigned_gpus?: unknown
  diagnosis_available: boolean
  diagnosis_count: number
  diagnosis_severity: 'error' | 'warning' | 'info' | null
}
