import { sameUuid } from '../utils/uuid.ts'
import type { DatasetSchemaField, DatasetSchemaRecord } from '../types/datasetSchema.ts'

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Schema response unavailable')
  return value as Record<string, unknown>
}
function exactKeys(value: Record<string, unknown>, keys: string[]): void {
  if (Object.keys(value).some(key => !keys.includes(key))) throw new Error('Schema response has unknown fields')
}
function text(value: unknown): string {
  if (typeof value !== 'string') throw new Error('Schema response text unavailable')
  return value
}
function parseField(value: unknown): DatasetSchemaField {
  const field = record(value)
  exactKeys(field, ['name', 'type', 'nullable', 'constraints'])
  if (typeof field.nullable !== 'boolean') throw new Error('Schema field nullable unavailable')
  return {
    name: text(field.name), type: text(field.type), nullable: field.nullable,
    ...(field.constraints === undefined ? {} : { constraints: record(field.constraints) }),
  }
}
export function parseDatasetSchema(value: unknown, versionId: string): DatasetSchemaRecord | null {
  if (value === null) return null
  const item = record(value)
  exactKeys(item, ['id','dataset_version_id','project_id','schema_hash','fields_json','inferred','source_profile_id','created_by_id','created_at'])
  const id = text(item.id)
  const version = text(item.dataset_version_id)
  const project = text(item.project_id)
  const hash = text(item.schema_hash)
  if (!id || !project || !sameUuid(version, versionId) || !/^[a-f0-9]{64}$/i.test(hash)) throw new Error('Schema scope unavailable')
  if (!Array.isArray(item.fields_json) || item.fields_json.length > 500 || typeof item.inferred !== 'boolean') throw new Error('Schema fields unavailable')
  if (typeof item.created_by_id !== 'number' || !Number.isInteger(item.created_by_id) || item.created_by_id < 0) throw new Error('Schema creator unavailable')
  return {
    id, dataset_version_id: version, project_id: project, schema_hash: hash,
    fields_json: item.fields_json.map(parseField), inferred: item.inferred,
    source_profile_id: item.source_profile_id === null ? null : text(item.source_profile_id),
    created_by_id: item.created_by_id, created_at: text(item.created_at),
  }
}
