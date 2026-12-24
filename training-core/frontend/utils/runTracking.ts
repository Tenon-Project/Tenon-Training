export interface RunDisplayIdentity {
  id: string
  name: string
  display_name?: string
  job_name?: string
  attempt_no?: number | null
}

export function parseRunDisplayIdentity(value: Record<string, unknown>): Pick<RunDisplayIdentity, 'display_name' | 'job_name' | 'attempt_no'> {
  return {
    ...(typeof value.display_name === 'string' ? { display_name: value.display_name } : {}),
    ...(typeof value.job_name === 'string' ? { job_name: value.job_name } : {}),
    ...(typeof value.attempt_no === 'number' && Number.isSafeInteger(value.attempt_no) && value.attempt_no > 0 ? { attempt_no: value.attempt_no } : value.attempt_no === null ? { attempt_no: null } : {}),
  }
}

const automaticRunName = /^(?:venv|docker|runner):[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function formatRunDisplayName(run: RunDisplayIdentity, unnamed: string): string {
  const raw = typeof run.name === 'string' ? run.name.trim() : ''
  const display = typeof run.display_name === 'string' ? run.display_name.trim() : ''
  const base = display || (run.display_name === undefined && raw && !automaticRunName.test(raw) ? raw : '') || `${unnamed}${run.id ? ` · ${run.id.slice(0, 8)}` : ''}`
  return Number.isSafeInteger(run.attempt_no) && Number(run.attempt_no) > 0 ? `${base} #${run.attempt_no}` : base
}

export function formatDistinctRunDisplayName(run: RunDisplayIdentity, peers: RunDisplayIdentity[], unnamed: string): string {
  const label = formatRunDisplayName(run, unnamed)
  return peers.some(peer => peer.id !== run.id && formatRunDisplayName(peer, unnamed) === label) ? `${label} · ${run.id.slice(0, 8)}` : label
}

export interface TrackingRunListItem extends RunDisplayIdentity {
  id: string
  project_id: string
  experiment_id: string
  job_id?: string
  name: string
  status: string
  source: string
  framework: string
  created_by_user_id: number
  tags: Record<string, string>
  started_at?: string | null
  ended_at?: string | null
  created_at?: string | null
  presentation?: TrackingRunPresentation
}

export interface TrackingRunPresentation {
  experiment_name: string
  datasets: Array<{ name: string; version: string }>
  environment: { name: string; version: number } | null
  latest_metric: { name: string; value: string } | null
}

export interface TrackingRunSearchPage {
  items: TrackingRunListItem[]
  total: number
  limit: number
  offset: number
}

export interface ComparisonRun extends RunDisplayIdentity {
  id: string
  name: string
  status: string
  framework: string
  source: string
  started_at?: string | null
  ended_at?: string | null
}

export interface ComparisonPoint {
  step: number
  value: string
  wall_time?: string | null
}

export interface ComparisonSeries {
  run_id: string
  points: ComparisonPoint[]
  raw_points: number
  downsampled: boolean
}

export interface ComparisonMetric {
  name: string
  direction: string
  per_run: ComparisonSeries[]
}

export interface ComparisonValue {
  run_id: string
  value: string
}

export interface ComparisonParameter {
  key: string
  values: ComparisonValue[]
}

export interface ComparisonTag {
  key: string
  values: ComparisonValue[]
}

export interface ComparisonRankingItem {
  run_id: string
  value: string
}

export interface ComparisonRanking {
  direction: string
  items: ComparisonRankingItem[]
  best_run_id: string | null
}

export interface RunComparisonResponse {
  runs: ComparisonRun[]
  metrics: ComparisonMetric[]
  params: ComparisonParameter[]
  tags: ComparisonTag[]
  rankings: Record<string, ComparisonRanking>
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function optionalString(value: unknown): string | null | undefined {
  if (value === null) return null
  return typeof value === 'string' ? value : undefined
}

function parseTags(value: unknown): Record<string, string> {
  if (!isRecord(value)) return {}
  const tags: Record<string, string> = {}
  for (const [key, raw] of Object.entries(value)) {
    if (typeof raw === 'string' || typeof raw === 'number' || typeof raw === 'boolean') {
      tags[key] = String(raw)
    }
  }
  return tags
}

function parseRunPresentation(value: unknown): TrackingRunPresentation | undefined {
  if (value === undefined) return undefined
  if (!isRecord(value) || typeof value.experiment_name !== 'string' || !Array.isArray(value.datasets)) return undefined
  const datasets: Array<{ name: string; version: string }> = []
  for (const dataset of value.datasets) {
    if (!isRecord(dataset) || typeof dataset.name !== 'string' || typeof dataset.version !== 'string') return undefined
    datasets.push({ name: dataset.name, version: dataset.version })
  }
  const environment = value.environment
  let parsedEnvironment: { name: string; version: number } | null = null
  if (environment !== null) {
    if (!isRecord(environment) || typeof environment.name !== 'string' || typeof environment.version !== 'number' || !Number.isInteger(environment.version) || environment.version < 1) return undefined
    parsedEnvironment = { name: environment.name, version: environment.version }
  }
  const latestMetric = value.latest_metric
  let parsedMetric: { name: string; value: string } | null = null
  if (latestMetric !== null) {
    if (!isRecord(latestMetric) || typeof latestMetric.name !== 'string' || typeof latestMetric.value !== 'string') return undefined
    parsedMetric = { name: latestMetric.name, value: latestMetric.value }
  }
  return {
    experiment_name: value.experiment_name,
    datasets,
    environment: parsedEnvironment,
    latest_metric: parsedMetric,
  }
}

function parseRunItem(value: unknown): TrackingRunListItem | null {
  if (!isRecord(value)) return null
  if (
    typeof value.id !== 'string' ||
    typeof value.project_id !== 'string' ||
    typeof value.experiment_id !== 'string' ||
    typeof value.name !== 'string' ||
    typeof value.status !== 'string' ||
    typeof value.source !== 'string' ||
    typeof value.framework !== 'string' ||
    typeof value.created_by_user_id !== 'number'
  ) return null
  const jobId = typeof value.job_id === 'string' && value.job_id ? value.job_id : undefined
  const presentation = parseRunPresentation(value.presentation)
  if (value.presentation !== undefined && !presentation) return null
  return {
    id: value.id,
    project_id: value.project_id,
    experiment_id: value.experiment_id,
    job_id: jobId,
    name: value.name,
    ...parseRunDisplayIdentity(value),
    status: value.status,
    source: value.source,
    framework: value.framework,
    created_by_user_id: value.created_by_user_id,
    tags: parseTags(value.tags),
    started_at: optionalString(value.started_at),
    ended_at: optionalString(value.ended_at),
    created_at: optionalString(value.created_at),
    presentation,
  }
}

export function parseTrackingRunsResponse(value: unknown): TrackingRunListItem[] {
  if (!isRecord(value) || !Array.isArray(value.list)) {
    throw new Error('Training runs response unavailable')
  }
  const items = value.list.map(parseRunItem)
  if (items.some(item => item === null)) throw new Error('Training runs response unavailable')
  return items.filter((item): item is TrackingRunListItem => item !== null)
}

export function parseTrackingRunSearchPage(value: unknown): TrackingRunSearchPage {
  if (!isRecord(value) || !Array.isArray(value.items) || typeof value.total !== 'number' || !Number.isInteger(value.total) || value.total < 0) {
    throw new Error('Training run search response unavailable')
  }
  const items = value.items.map(parseRunItem)
  if (items.some(item => item === null)) throw new Error('Training run search response unavailable')
  const limit = typeof value.limit === 'number' && Number.isInteger(value.limit) && value.limit > 0 ? value.limit : 50
  const offset = typeof value.offset === 'number' && Number.isInteger(value.offset) && value.offset >= 0 ? value.offset : 0
  return {
    items: items.filter((item): item is TrackingRunListItem => item !== null),
    total: value.total,
    limit,
    offset,
  }
}

function parseComparisonRun(value: unknown): ComparisonRun | null {
  if (!isRecord(value)) return null
  if (
    typeof value.id !== 'string' ||
    typeof value.name !== 'string' ||
    typeof value.status !== 'string' ||
    typeof value.framework !== 'string' ||
    typeof value.source !== 'string'
  ) return null
  return {
    id: value.id,
    name: value.name,
    ...parseRunDisplayIdentity(value),
    status: value.status,
    framework: value.framework,
    source: value.source,
    started_at: optionalString(value.started_at),
    ended_at: optionalString(value.ended_at),
  }
}

function parseComparisonSeries(value: unknown): ComparisonSeries | null {
  if (!isRecord(value) || typeof value.run_id !== 'string' || typeof value.raw_points !== 'number' || typeof value.downsampled !== 'boolean' || !Array.isArray(value.points)) return null
  const points: ComparisonPoint[] = []
  for (const point of value.points) {
    if (!isRecord(point) || typeof point.step !== 'number' || typeof point.value !== 'string') return null
    points.push({ step: point.step, value: point.value, wall_time: optionalString(point.wall_time) })
  }
  return { run_id: value.run_id, points, raw_points: value.raw_points, downsampled: value.downsampled }
}

function parseComparisonMetric(value: unknown): ComparisonMetric | null {
  if (!isRecord(value) || typeof value.name !== 'string' || typeof value.direction !== 'string' || !Array.isArray(value.per_run)) return null
  const perRun = value.per_run.map(parseComparisonSeries)
  if (perRun.some(item => item === null)) return null
  return { name: value.name, direction: value.direction, per_run: perRun.filter((item): item is ComparisonSeries => item !== null) }
}

function parseComparisonValues(value: unknown): ComparisonValue[] | null {
  if (!isRecord(value) || Array.isArray(value)) return null
  const values: ComparisonValue[] = []
  for (const [runId, rawValue] of Object.entries(value)) {
    if (typeof rawValue !== 'string') return null
    values.push({ run_id: runId, value: rawValue })
  }
  return values
}

function parseComparisonRows(value: unknown): ComparisonParameter[] | null {
  if (!Array.isArray(value)) return null
  const rows: ComparisonParameter[] = []
  for (const row of value) {
    if (!isRecord(row) || typeof row.key !== 'string') return null
    const values = parseComparisonValues(row.values)
    if (!values) return null
    rows.push({ key: row.key, values })
  }
  return rows
}

function parseRankings(value: unknown): Record<string, ComparisonRanking> | null {
  if (!isRecord(value)) return null
  const rankings: Record<string, ComparisonRanking> = {}
  for (const [name, raw] of Object.entries(value)) {
    if (!isRecord(raw) || typeof raw.direction !== 'string' || !(raw.best_run_id === null || typeof raw.best_run_id === 'string') || !Array.isArray(raw.items)) return null
    const items: ComparisonRankingItem[] = []
    for (const item of raw.items) {
      if (!isRecord(item) || typeof item.run_id !== 'string' || typeof item.value !== 'string') return null
      items.push({ run_id: item.run_id, value: item.value })
    }
    rankings[name] = { direction: raw.direction, items, best_run_id: raw.best_run_id }
  }
  return rankings
}

export function parseRunComparisonResponse(value: unknown): RunComparisonResponse {
  if (!isRecord(value) || !Array.isArray(value.runs) || !Array.isArray(value.metrics)) {
    throw new Error('Training comparison response unavailable')
  }
  const runs = value.runs.map(parseComparisonRun)
  const metrics = value.metrics.map(parseComparisonMetric)
  const params = parseComparisonRows(value.params)
  const tags = parseComparisonRows(value.tags)
  const rankings = parseRankings(value.rankings)
  if (runs.some(item => item === null) || metrics.some(item => item === null) || !params || !tags || !rankings) {
    throw new Error('Training comparison response unavailable')
  }
  return {
    runs: runs.filter((item): item is ComparisonRun => item !== null),
    metrics: metrics.filter((item): item is ComparisonMetric => item !== null),
    params,
    tags,
    rankings,
  }
}
