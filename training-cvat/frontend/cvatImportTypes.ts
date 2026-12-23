export type { CvatConnectionSummary } from './cvatConnectionTypes.ts'

export interface CvatResourceSummary {
  id: number
  name: string
  updated_date?: string
  subset?: string
}

export interface CvatTemplateSummary {
  id: string
  display_name: string
  include_images: boolean
  environment_requirement?: string
}

export interface CvatImportReviewSummary {
  connection: string
  resource: string
  resourceKind: string
  template: string
}

export interface CvatImportRunSummary {
  id: string
  project_id?: string
  connection_id?: string
  source_kind: string
  source_id: number
  source_name_snapshot: string
  dataset_name: string
  template_id: string
  format_name_snapshot?: string
  include_images?: boolean
  requested_version: string
  status: string
  progress: number
  superseded_by_id?: string | null
  dismissed?: boolean
  card_cancelled?: boolean
  error_code?: string
  error_summary?: string
  content_hash?: string
  target_dataset_id?: string | null
  bootstrap_main?: boolean
  target_branch_id?: string | null
  source_version_id?: string | null
  dataset_id?: string | null
  dataset_version_id?: string | null
  data_entry_path?: string
  validation_summary?: Record<string, unknown>
  created_at?: string
  updated_at?: string
  completed_at?: string | null
}
