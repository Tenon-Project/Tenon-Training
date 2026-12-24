import { sameUuid } from './uuid.ts'
import { parseRunDisplayIdentity, type RunDisplayIdentity } from './runTracking.ts'

export interface ReportRun extends RunDisplayIdentity {
  id: string
  name: string
  status: string
  framework: string
}

export function mergeReportRuns(previous: ReportRun[], rows: unknown[], experimentId: string): ReportRun[] {
  const runs = new Map(previous.map(run => [run.id, run]))
  for (const row of rows) {
    if (!isRecord(row) || typeof row.id !== 'string' || typeof row.name !== 'string'
      || typeof row.status !== 'string' || typeof row.framework !== 'string') {
      throw new Error('Training run response unavailable')
    }
    if (experimentId && row.experiment_id != null &&
      (typeof row.experiment_id !== 'string' || !sameUuid(row.experiment_id, experimentId))) continue
    runs.set(row.id, { id: row.id, name: row.name, ...parseRunDisplayIdentity(row), status: row.status, framework: row.framework })
  }
  return [...runs.values()]
}

export interface ExperimentReportRecord {
  id: string
  project_id: string
  experiment_id?: string
  title: string
  format: string
  snapshot?: unknown
  object_key?: string
  size_bytes: number
  created_by_user_id: number
  created_at?: string | null
  updated_at?: string | null
}

export interface ReportRunSummary extends RunDisplayIdentity {
  id: string
  name: string
  status: string
  framework: string
  source?: string
  started_at?: string | null
  ended_at?: string | null
}

export interface ReportMetricPoint {
  step: number
  value: number
  wall_time?: string | null
}

export interface ReportMetricSeries {
  run_id: string
  points: ReportMetricPoint[]
  raw_points: number
  downsampled: boolean
}

export interface ReportMetricComparison {
  name: string
  direction: string
  per_run: ReportMetricSeries[]
}

export interface ReportRunValue {
  run_id: string
  value: string
}

export interface ReportKeyComparison {
  key: string
  values: ReportRunValue[]
}

export interface ReportRankingItem {
  run_id: string
  value: number
}

export interface ReportRanking {
  direction: string
  items: ReportRankingItem[]
  best_run_id?: string | null
}

export interface ReportComparison {
  runs: ReportRunSummary[]
  metrics: ReportMetricComparison[]
  params: ReportKeyComparison[]
  tags: ReportKeyComparison[]
  rankings: Record<string, ReportRanking>
}

export interface ReportExperimentSummary {
  id: string
  name: string
  project_id: string
}

export interface ReportSnapshot {
  title: string
  markdown: string
  experiment?: ReportExperimentSummary
  comparison?: ReportComparison
  request?: Record<string, unknown>
}

export interface ReportListResponse {
  list: ExperimentReportRecord[]
  total?: number
}

export interface ExperimentArchiveRecord {
  id: string
  project_id: string
  experiment_id?: string
  job_id?: string
  bundle_object_key?: string
  bundle_size_bytes: number
  bundle_sha256: string
  summary_json: Record<string, unknown>
  archived_at?: string | null
}

type UnknownRecord = Record<string, unknown>

function isRecord(value: unknown): value is UnknownRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isString(value: unknown): value is string {
  return typeof value === 'string'
}

function numberValue(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

function requiredString(value: unknown, field: string): string {
  if (!isString(value)) throw new Error(`Training report field ${field} unavailable`)
  return value
}

function optionalString(value: unknown, field: string): string | undefined {
  if (value === undefined || value === null) return undefined
  if (!isString(value)) throw new Error(`Training report field ${field} unavailable`)
  return value
}

function optionalDate(value: unknown, field: string): string | null | undefined {
  if (value === undefined || value === null) return value as null | undefined
  return optionalString(value, field) ?? null
}

function parseRun(value: unknown): ReportRunSummary {
  if (!isRecord(value)) throw new Error('Training report run response unavailable')
  return {
    id: requiredString(value.id, 'run.id'),
    name: requiredString(value.name, 'run.name'),
    ...parseRunDisplayIdentity(value),
    status: requiredString(value.status, 'run.status'),
    framework: requiredString(value.framework, 'run.framework'),
    source: optionalString(value.source, 'run.source'),
    started_at: optionalDate(value.started_at, 'run.started_at'),
    ended_at: optionalDate(value.ended_at, 'run.ended_at'),
  }
}

function parseMetricPoint(value: unknown): ReportMetricPoint {
  if (!isRecord(value)) throw new Error('Training report metric point unavailable')
  const step = numberValue(value.step)
  const metricValue = numberValue(value.value)
  if (step === null || metricValue === null) throw new Error('Training report metric point unavailable')
  return {
    step,
    value: metricValue,
    wall_time: optionalDate(value.wall_time, 'metric.wall_time'),
  }
}

function parseMetricSeries(value: unknown): ReportMetricSeries {
  if (!isRecord(value) || !Array.isArray(value.points)) {
    throw new Error('Training report metric series unavailable')
  }
  const rawPoints = numberValue(value.raw_points)
  if (rawPoints === null || typeof value.downsampled !== 'boolean') {
    throw new Error('Training report metric series unavailable')
  }
  return {
    run_id: requiredString(value.run_id, 'metric.run_id'),
    points: value.points.map(parseMetricPoint),
    raw_points: rawPoints,
    downsampled: value.downsampled,
  }
}

function parseMetric(value: unknown): ReportMetricComparison {
  if (!isRecord(value) || !Array.isArray(value.per_run)) {
    throw new Error('Training report metric comparison unavailable')
  }
  return {
    name: requiredString(value.name, 'metric.name'),
    direction: requiredString(value.direction, 'metric.direction'),
    per_run: value.per_run.map(parseMetricSeries),
  }
}

function parseRunValues(value: unknown, field: string): ReportRunValue[] {
  if (!isRecord(value)) throw new Error(`Training report ${field} values unavailable`)
  return Object.entries(value).map(([runId, runValue]) => {
    if (!isString(runValue) && typeof runValue !== 'number' && typeof runValue !== 'boolean') {
      throw new Error(`Training report ${field} value unavailable`)
    }
    return { run_id: runId, value: String(runValue) }
  })
}

function parseKeyComparison(value: unknown, field: string): ReportKeyComparison {
  if (!isRecord(value)) throw new Error(`Training report ${field} comparison unavailable`)
  return {
    key: requiredString(value.key, `${field}.key`),
    values: parseRunValues(value.values, field),
  }
}

function parseRanking(value: unknown, field: string): ReportRanking {
  if (!isRecord(value) || !Array.isArray(value.items)) {
    throw new Error(`Training report ranking ${field} unavailable`)
  }
  return {
    direction: requiredString(value.direction, `${field}.direction`),
    items: value.items.map(item => {
      if (!isRecord(item)) throw new Error(`Training report ranking ${field} item unavailable`)
      const numeric = numberValue(item.value)
      if (numeric === null) throw new Error(`Training report ranking ${field} item unavailable`)
      return {
        run_id: requiredString(item.run_id, `${field}.run_id`),
        value: numeric,
      }
    }),
    best_run_id: value.best_run_id === undefined || value.best_run_id === null
      ? value.best_run_id as null | undefined
      : requiredString(value.best_run_id, `${field}.best_run_id`),
  }
}

function parseComparison(value: unknown): ReportComparison | undefined {
  if (value === undefined || value === null) return undefined
  if (!isRecord(value) || !Array.isArray(value.runs) || !Array.isArray(value.metrics)
    || !Array.isArray(value.params) || !Array.isArray(value.tags) || !isRecord(value.rankings)) {
    throw new Error('Training report comparison unavailable')
  }
  const rankings = Object.fromEntries(
    Object.entries(value.rankings).map(([name, ranking]) => [name, parseRanking(ranking, name)]),
  )
  return {
    runs: value.runs.map(parseRun),
    metrics: value.metrics.map(parseMetric),
    params: value.params.map(item => parseKeyComparison(item, 'parameter')),
    tags: value.tags.map(item => parseKeyComparison(item, 'tag')),
    rankings,
  }
}

export function parseReportRecord(value: unknown): ExperimentReportRecord {
  if (!isRecord(value)
    || !isString(value.id)
    || !isString(value.project_id)
    || !isString(value.title)
    || !isString(value.format)
    || typeof value.size_bytes !== 'number'
    || !Number.isFinite(value.size_bytes)
    || typeof value.created_by_user_id !== 'number') {
    throw new Error('Training report response unavailable')
  }
  return {
    id: value.id,
    project_id: value.project_id,
    experiment_id: optionalString(value.experiment_id, 'experiment_id'),
    title: value.title,
    format: value.format,
    snapshot: value.snapshot,
    object_key: optionalString(value.object_key, 'object_key'),
    size_bytes: value.size_bytes,
    created_by_user_id: value.created_by_user_id,
    created_at: optionalDate(value.created_at, 'created_at'),
    updated_at: optionalDate(value.updated_at, 'updated_at'),
  }
}

export function parseReportListResponse(value: unknown): ExperimentReportRecord[] {
  if (!Array.isArray(value)) throw new Error('Training report list response unavailable')
  return value.map(parseReportRecord)
}

export interface ReportCatalogPage {
  list: ExperimentReportRecord[]
  total: number
  page: number
  page_size: number
}

export function parseReportCatalog(value: unknown): ReportCatalogPage {
  if (!isRecord(value) || Object.keys(value).some(key => !['list', 'total', 'page', 'page_size'].includes(key))
    || !Array.isArray(value.list) || !Number.isInteger(value.total) || !Number.isInteger(value.page)
    || !Number.isInteger(value.page_size) || typeof value.total !== 'number' || value.total < 0 || value.total > 500
    || typeof value.page !== 'number' || value.page < 1 || typeof value.page_size !== 'number' || value.page_size < 1 || value.page_size > 200) {
    throw new Error('Training report catalog unavailable')
  }
  const allowed = new Set(['id', 'project_id', 'experiment_id', 'title', 'format', 'size_bytes', 'created_by_user_id', 'created_at', 'updated_at'])
  const list = value.list.map(item => {
    if (!isRecord(item) || Object.keys(item).some(key => !allowed.has(key))) throw new Error('Training report catalog entry unavailable')
    const record = parseReportRecord(item)
    if (!Number.isInteger(record.size_bytes) || record.size_bytes < 0 || !Number.isInteger(record.created_by_user_id) || record.created_by_user_id < 1) throw new Error('Training report catalog entry unavailable')
    return record
  })
  if (list.length > value.page_size || list.length > value.total) throw new Error('Training report catalog count unavailable')
  return { list, total: value.total, page: value.page, page_size: value.page_size }
}

export function parseReportSnapshot(value: unknown): ReportSnapshot {
  if (!isRecord(value)) throw new Error('Training report snapshot unavailable')
  const experiment = value.experiment
  let experimentSummary: ReportExperimentSummary | undefined
  if (experiment !== undefined && experiment !== null) {
    if (!isRecord(experiment)) throw new Error('Training report experiment snapshot unavailable')
    experimentSummary = {
      id: requiredString(experiment.id, 'experiment.id'),
      name: requiredString(experiment.name, 'experiment.name'),
      project_id: requiredString(experiment.project_id, 'experiment.project_id'),
    }
  }
  return {
    title: requiredString(value.title, 'snapshot.title'),
    markdown: requiredString(value.markdown, 'snapshot.markdown'),
    experiment: experimentSummary,
    comparison: parseComparison(value.comparison),
    request: value.request === undefined || value.request === null
      ? undefined
      : isRecord(value.request) ? value.request : (() => { throw new Error('Training report request unavailable') })(),
  }
}

export function parseArchiveListResponse(value: unknown): ExperimentArchiveRecord[] {
  if (!isRecord(value) || !Array.isArray(value.list)) throw new Error('Training archive list response unavailable')
  return value.list.map(item => {
    if (!isRecord(item) || typeof item.id !== 'string' || typeof item.project_id !== 'string'
      || typeof item.bundle_size_bytes !== 'number' || !Number.isFinite(item.bundle_size_bytes)
      || typeof item.bundle_sha256 !== 'string') {
      throw new Error('Training archive response unavailable')
    }
    return {
      id: item.id,
      project_id: item.project_id,
      experiment_id: optionalString(item.experiment_id, 'archive.experiment_id'),
      job_id: optionalString(item.job_id, 'archive.job_id'),
      bundle_object_key: optionalString(item.bundle_object_key, 'archive.bundle_object_key'),
      bundle_size_bytes: item.bundle_size_bytes,
      bundle_sha256: item.bundle_sha256,
      summary_json: item.summary_json === undefined || item.summary_json === null
        ? {}
        : isRecord(item.summary_json) ? item.summary_json : (() => { throw new Error('Training archive summary unavailable') })(),
      archived_at: optionalDate(item.archived_at, 'archive.archived_at'),
    }
  })
}
