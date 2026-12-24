import type { TrainingJobListItem } from '../types/experimentDetail.ts'

type JobTimes = Pick<TrainingJobListItem, 'submitted_at' | 'started_at' | 'finished_at' | 'state_changed_at'>
function validTime(value: string | null): { value: string; timestamp: number } | null {
  if (!value) return null
  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp) ? { value, timestamp } : null
}

export function jobActivityTime(job: JobTimes) {
  return [job.submitted_at, job.started_at, job.finished_at, job.state_changed_at]
    .map(validTime).reduce<ReturnType<typeof validTime>>((latest, time) =>
      time && (!latest || time.timestamp > latest.timestamp) ? time : latest, null)
}

/** Latest task, not latest transition of an older task. */
export function latestSubmittedJob<T extends JobTimes>(jobs: readonly T[]): T | undefined {
  return [...jobs].sort((a, b) => {
    const submission = (j: JobTimes) => validTime(j.submitted_at)?.timestamp ?? jobActivityTime(j)?.timestamp ?? -Infinity
    return submission(b) - submission(a) || (jobActivityTime(b)?.timestamp ?? 0) - (jobActivityTime(a)?.timestamp ?? 0)
  })[0]
}
function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null
}
function label(value: unknown) { return typeof value === 'string' ? value.trim() : '' }

export function gpuSummary(assigned: unknown, request: unknown, words: {
  unknown: string; automatic: string; memory: (value: number) => string
}): string {
  // The list projection contains only authoritative current/latest allocation IDs.
  if (Array.isArray(assigned) && assigned.length > 0) {
    const rows = assigned.map(record)
    const groups = new Map<string, number>()
    for (const row of rows) {
      const model = label(row?.model) || words.unknown
      groups.set(model, (groups.get(model) ?? 0) + 1)
    }
    return [...groups].map(([model, count]) => `${model}×${count}`).join(' / ')
  }
  const gpu = record(request)
  const count = gpu?.count
  if (gpu?.kind === 'cpu' || count === 0) return '—'
  if (typeof count !== 'number' || !Number.isInteger(count) || count < 1) return '—'
  const model = label(gpu?.model), vendor = label(gpu?.vendor)
  const spec = model || (vendor ? `${words.automatic} (${vendor})` : words.automatic)
  const memory = gpu?.min_memory_gb
  return `${spec}×${count}${typeof memory === 'number' && Number.isFinite(memory) && memory > 0 ? ` · ${words.memory(memory)}` : ''}`
}
