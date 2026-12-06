export interface DatasetSchemaField {
  name: string
  type: string
  nullable: boolean
  constraints?: Record<string, unknown>
}

export interface DatasetSchemaRecord {
  id: string
  dataset_version_id: string
  project_id: string
  schema_hash: string
  fields_json: DatasetSchemaField[]
  inferred: boolean
  source_profile_id: string | null
  created_by_id: number
  created_at: string
}
