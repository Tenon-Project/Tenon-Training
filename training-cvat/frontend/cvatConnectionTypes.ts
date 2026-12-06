export interface CvatConnectionSummary {
  id: string
  project_id: string
  name: string
  base_url: string
  organization_slug: string
  enabled: boolean
  token_configured: boolean
  created_by_user_id: number
  last_test_status: CvatConnectionTestStatus
  last_tested_at: string | null
  last_test_version: string
  last_test_template_count: number
  last_test_error_code: string
  created_at: string
  updated_at: string
}

export interface CvatConnectionTestResult {
  version: string
  templates: number
}

export type CvatConnectionTestStatus = 'never' | 'connected' | 'failed'
