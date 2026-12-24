import { sameUuid } from '../utils/uuid.ts'
import { hasUnsafeUrlCharacters } from './urlCharacters.ts'

export interface JobArtifactScope {
  id: string
  jobId: string
  projectId: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function matchesScope(value: unknown, scope: JobArtifactScope): value is Record<string, unknown> {
  return isRecord(value) && typeof value.id === 'string' && sameUuid(value.id, scope.id)
    && typeof value.job_id === 'string' && sameUuid(value.job_id, scope.jobId)
    && typeof value.project_id === 'string' && sameUuid(value.project_id, scope.projectId)
}

export function parseJobArtifactDownload(value: unknown, scope: JobArtifactScope): string {
  if (!isRecord(value) || !matchesScope(value.artifact, scope) || value.artifact.deleted !== false
    || typeof value.download_url !== 'string' || !value.download_url
    || hasUnsafeUrlCharacters(value.download_url)
    || typeof value.expires_seconds !== 'number' || !Number.isInteger(value.expires_seconds)
    || value.expires_seconds < 60 || value.expires_seconds > 3600) {
    throw new Error('Invalid artifact download response')
  }
  const url = value.download_mode === 'guarded_stream' ? new URL(value.download_url, window.location.origin) : new URL(value.download_url)
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.hash) {
    throw new Error('Invalid artifact download URL')
  }
  return value.download_url
}

export function parseJobArtifactDeletion(value: unknown, scope: JobArtifactScope): void {
  if (!matchesScope(value, scope) || value.deleted !== true) throw new Error('Invalid artifact deletion response')
}

export function parseJobCheckpointMark(value: unknown, scope: JobArtifactScope, kind: 'latest' | 'best'): void {
  if (!matchesScope(value, scope) || (kind === 'latest' ? value.is_latest : value.is_best) !== true) {
    throw new Error('Invalid checkpoint mark response')
  }
}
