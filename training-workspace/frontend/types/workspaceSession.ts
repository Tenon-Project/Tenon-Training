export interface Workspace {
  id: string
  name: string
  state: string
  desired_state: string
  runtime_pool_id: string
  runtime_template_version_id: string
  resource_class: string
  version: number
  owner_user_id: number
  owner_name?: string
  owner_email?: string
  idle_timeout_seconds?: number
  max_runtime_seconds?: number
  last_activity_at: string | null
  last_started_at: string | null
  stopped_at?: string | null
  idle_deadline: string | null
  max_run_deadline: string | null
  storage_logical_bytes: number
  storage_physical_bytes: number
  storage_inodes: number
  storage_usage_generation: number
  storage_measured_at: string | null
  storage_status: 'unknown' | 'within_limit' | 'warning' | 'over_limit'
  storage_freshness: 'unknown' | 'fresh' | 'stale'
  disk_quota_bytes: number
  storage_backend?: 'named' | 'loop_ext4' | 'zfs_dataset'
  disk_quota_metric?: 'logical_bytes' | 'referenced_bytes'
  disk_hard_quota?: boolean
  storage_referenced_usage_verified?: boolean
  storage_backend_verified_at?: number
  disk_quota_inodes: number
  can_resize?: boolean
  environment_managed?: boolean
  desired_disk_bytes?: number | null
  storage_recovery_mode?: boolean
  dirty_state: 'unknown' | 'clean' | 'dirty'
  unsaved_file_count: number
  git_change_count: number
  active_terminal_count: number
  active_task_count: number
  debug_active: boolean
  runtime_status_at: string | null
  updated_at: string
  runtime_pool_name?: string
  runtime_target_kind?: string
  runtime_binding_state?: string
  runtime_placement_available?: boolean
}

export interface SessionRow extends Workspace {
  project_id: string
  project_name: string
}

export interface WorkspaceOperationResult {
  job_id?: string
  job_state?: string
  forced_with_unsaved_risk?: boolean
  reason?: string
}

export interface WorkspaceOperation {
  id: string
  workspace_id: string
  actor_user_id: number
  kind: string
  state: string
  attempts: number
  error_code: string
  error_message: string
  result: WorkspaceOperationResult
  started_at: string | null
  completed_at: string | null
  created_at: string
  updated_at: string
}

export interface WorkspaceTrafficSummary {
  workspace_id: string
  window_count: number
  ingress_bytes: number
  egress_bytes: number
  peak_connections: number
  active_milliseconds: number
  rate_limit_events: number
  backpressure_milliseconds: number
  abnormal_disconnects: number
}
export interface Project {
  id: string
  name: string
}

export interface RuntimeTemplate {
  id: string
  name: string
  version: number
  architectures: string[]
  rollout_state: string
}

export interface RuntimePool {
  id: string
  name: string
  target_kind: string
  storage_mode: string
  architectures: string[]
  health: string
  draining: boolean
  available: boolean
}

export interface AdminWorkspaceCatalog {
  projects: Project[]
  templates: RuntimeTemplate[]
  runtime_pools: RuntimePool[]
  items: SessionRow[]
}

export interface WorkspaceTelemetryItem {
  workspace_id: string
  state: string
  cpu_percent: number | null
  cpu_limit_millicores: number | null
  memory_used_bytes: number | null
  memory_limit_bytes: number | null
  memory_percent: number | null
  storage_used_bytes: number
  storage_quota_bytes: number
  storage_percent: number | null
  storage_status: string
  network_ingress_bytes: number | null
  network_egress_bytes: number | null
  network_peak_connections: number | null
  gpu_percent: number | null
  gpu_memory_used_bytes: number | null
  gpu_memory_total_bytes: number | null
  gpu_count: number | null
  sampled_at: string | null
}

export interface AdminWorkspaceTelemetrySnapshot {
  sampled_at: string | null
  items: WorkspaceTelemetryItem[]
}
