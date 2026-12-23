import type { CvatImportRunSummary } from '../cvatImportTypes.ts'

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function requiredString(value: Record<string, unknown>, key: string): boolean {
  return typeof value[key] === 'string' && value[key].trim().length > 0
}

function requiredSafeInteger(value: Record<string, unknown>, key: string): boolean {
  return typeof value[key] === 'number' && Number.isSafeInteger(value[key])
}

function optionalFieldsValid(value: Record<string, unknown>): boolean {
  const stringKeys = ['project_id', 'connection_id', 'format_name_snapshot', 'error_code', 'error_summary',
    'content_hash', 'data_entry_path', 'created_at', 'updated_at']
  return stringKeys.every(key => value[key] === undefined || typeof value[key] === 'string')
    && ['dataset_id', 'dataset_version_id', 'superseded_by_id', 'completed_at'].every(key => value[key] === undefined || value[key] === null || typeof value[key] === 'string')
    && ['include_images', 'dismissed', 'card_cancelled'].every(key => value[key] === undefined || typeof value[key] === 'boolean')
    && (value.validation_summary === undefined || isRecord(value.validation_summary))
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && /^(?:[a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$/i.test(value)
}

function sameResource(left: unknown, right: string): boolean {
  return isUuid(left) && isUuid(right)
    && left.replaceAll('-', '').toLowerCase() === right.replaceAll('-', '').toLowerCase()
}

export function parseCvatImportRun(value: unknown, scope?: { projectId: string; importRunId?: string }): CvatImportRunSummary {
  if (!isRecord(value)
    || !requiredString(value, 'id')
    || !requiredString(value, 'source_kind')
    || !requiredSafeInteger(value, 'source_id')
    || !requiredString(value, 'source_name_snapshot')
    || !requiredString(value, 'dataset_name')
    || !requiredString(value, 'template_id')
    || !requiredString(value, 'requested_version')
    || !requiredString(value, 'status')
    || !['queued', 'exporting', 'waiting_cvat', 'importing', 'validating', 'completed', 'failed', 'cancelled'].includes(String(value.status))
    || !['task', 'project'].includes(String(value.source_kind))
    || Number(value.source_id) <= 0
    || !requiredSafeInteger(value, 'progress')
    || !optionalFieldsValid(value)
    || typeof value.progress !== 'number'
    || value.progress < 0
    || value.progress > 100) {
    throw new Error('CVAT import run response unavailable')
  }
  if (scope && (!isUuid(value.id) || !sameResource(value.project_id, scope.projectId)
    || (scope.importRunId && !sameResource(value.id, scope.importRunId)))) {
    throw new Error('CVAT import run scope unavailable')
  }
  return value as unknown as CvatImportRunSummary
}

export function parseCvatImportRunList(value: unknown, projectId?: string): CvatImportRunSummary[] {
  if (!isRecord(value) || !Array.isArray(value.items)) {
    throw new Error('CVAT import run list response unavailable')
  }
  const items = value.items.map(item => parseCvatImportRun(item, projectId ? { projectId } : undefined))
  if (new Set(items.map(item => item.id.replaceAll('-', '').toLowerCase())).size !== items.length) {
    throw new Error('CVAT import run list response unavailable')
  }
  return items
}
