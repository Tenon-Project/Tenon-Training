import type { WorkspaceRuntimeFacts } from './workspaceRuntime.ts'

export interface WorkspaceDiagnosticWorkspace extends WorkspaceRuntimeFacts {
  id: string
  name: string
  project_id: string
  desired_state: string
  version: number
  owner_user_id: number
  owner_name?: string
  owner_email?: string
  last_activity_at: string | null
  last_started_at: string | null
  updated_at: string
  runtime_pool_name?: string
  runtime_target_kind?: string
  runtime_binding_state?: string
  runtime_placement_available?: boolean
}

export interface WorkspaceDiagnosticTraffic {
  window_count: number
  ingress_bytes: number
  egress_bytes: number
  peak_connections: number
  active_milliseconds: number
  rate_limit_events: number
  backpressure_milliseconds: number
  abnormal_disconnects: number
}

export interface WorkspaceDiagnosticOperation {
  kind: string
  state: string
  attempts: number
  error_code: string
  error_message: string
  updated_at: string
  result: {
    reason?: string
    job_id?: string
    snapshot_id?: string
    forced_with_unsaved_risk?: boolean
  }
}

export interface WorkspaceDiagnostics {
  workspace: WorkspaceDiagnosticWorkspace
  runtime: {
    pool_name: string
    target_kind: string
    binding_state: string
    placement_available: boolean
    synced_at: string | null
  }
  traffic: WorkspaceDiagnosticTraffic
  latest_operation: WorkspaceDiagnosticOperation | null
}
