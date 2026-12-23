export interface WorkspaceRuntimeFacts {
  state: string
  idle_timeout_seconds?: number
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
  desired_disk_bytes?: number | null
  storage_recovery_mode?: boolean
  environment_managed?: boolean
  disk_quota_inodes: number
  dirty_state: 'unknown' | 'clean' | 'dirty'
  unsaved_file_count: number
  git_change_count: number
  active_terminal_count: number
  active_task_count: number
  debug_active: boolean
  runtime_status_at: string | null
}
