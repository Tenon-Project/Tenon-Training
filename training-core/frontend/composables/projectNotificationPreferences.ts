import { sameUuid } from '../utils/uuid.ts'

export const projectAlertTypes = [
  ['jobSubmitted', 'job.submitted'], ['jobStarted', 'job.started'], ['jobCompleted', 'job.completed'],
  ['jobFailed', 'job.failed'], ['jobCancelled', 'job.cancelled'], ['jobSettled', 'job.settled'],
  ['jobDiagnosisUpdated', 'job.diagnosis.updated'], ['jobNoLogs', 'job.no_logs'], ['jobMetricsStalled', 'job.metrics_stalled'],
  ['queueWaitOverdue', 'queue.wait_overdue'], ['gangSchedulingFailed', 'gang.scheduling_failed'],
  ['gpuLowUtilization', 'gpu.low_utilization'], ['nodeOffline', 'node.offline'], ['nodeDrained', 'node.drained'],
  ['retryExhausted', 'retry.exhausted'], ['projectNearExhausted', 'budget.project_near_exhausted'],
  ['projectOverCommitted', 'budget.project_over_committed'], ['userNearExhausted', 'budget.user_near_exhausted'],
  ['userOverQuota', 'budget.user_over_quota'],
] as const
export interface ProjectNotificationDraft {
  enabled: boolean
  channels: string[]
  alert_types: string[]
  quiet_hours: { start?: string; end?: string }
  rate_limit_seconds: number
}
export interface ProjectNotificationPreferences extends ProjectNotificationDraft {
  id: string
  project_id: string
  user_id: number
  muted_until: string | null
}
const uuid = (value: unknown): value is string => typeof value === 'string' && /^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(value)
const record = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === 'object' && !Array.isArray(value))
function choices(value: unknown, allowed: readonly string[], maximum: number): string[] {
  if (!Array.isArray(value) || value.length > maximum || value.some(item => typeof item !== 'string' || !allowed.includes(item)) || new Set(value).size !== value.length) throw new Error('Invalid notification choices')
  return value as string[]
}
export function validQuietTime(value: unknown): boolean {
  return value === undefined || value === '' || (typeof value === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value))
}
export function notificationDraft(value: unknown): ProjectNotificationDraft {
  if (!record(value) || typeof value.enabled !== 'boolean' || !record(value.quiet_hours)
    || Object.keys(value.quiet_hours).some(key => !['start', 'end'].includes(key))
    || !validQuietTime(value.quiet_hours.start) || !validQuietTime(value.quiet_hours.end)
    || typeof value.rate_limit_seconds !== 'number' || !Number.isSafeInteger(value.rate_limit_seconds)
    || value.rate_limit_seconds < 60 || value.rate_limit_seconds > 86400) throw new Error('Invalid notification preferences')
  const quiet: ProjectNotificationDraft['quiet_hours'] = {}
  if (typeof value.quiet_hours.start === 'string' && value.quiet_hours.start) quiet.start = value.quiet_hours.start
  if (typeof value.quiet_hours.end === 'string' && value.quiet_hours.end) quiet.end = value.quiet_hours.end
  const channels = choices(value.channels, ['site', 'webhook'], 8)
  return { enabled: value.enabled, channels: channels.length ? [...channels] : ['site'],
    alert_types: [...choices(value.alert_types, projectAlertTypes.map(item => item[1]), 32)], quiet_hours: quiet, rate_limit_seconds: value.rate_limit_seconds }
}
export function parseProjectNotificationPreferences(value: unknown, projectId: string): ProjectNotificationPreferences {
  if (!record(value) || !uuid(value.id) || !uuid(value.project_id) || !sameUuid(value.project_id, projectId)
    || typeof value.user_id !== 'number' || !Number.isSafeInteger(value.user_id) || value.user_id <= 0
    || (value.muted_until !== null && (typeof value.muted_until !== 'string' || !Number.isFinite(Date.parse(value.muted_until))))) throw new Error('Invalid notification preference scope')
  return { ...notificationDraft(value), id: value.id, project_id: value.project_id, user_id: value.user_id, muted_until: value.muted_until as string | null }
}
