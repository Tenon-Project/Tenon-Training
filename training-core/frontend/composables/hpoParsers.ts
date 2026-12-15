import type { HpoSearchSpaceSpec, HpoStudy, HpoTrial } from '../types/hpo.ts'

type JsonRecord = Record<string, unknown>

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isFiniteInteger(value: unknown, minimum = 0): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= minimum
}

function finiteNumber(value: unknown): number | undefined {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : undefined
  }
  return undefined
}

function optionalNullableString(value: unknown): string | null | undefined {
  return value === undefined || value === null || typeof value === 'string' ? value as string | null | undefined : undefined
}

function parseSearchSpace(value: unknown): Record<string, HpoSearchSpaceSpec> {
  if (!isRecord(value)) throw new Error('HPO search space response unavailable')
  const result: Record<string, HpoSearchSpaceSpec> = {}
  for (const [name, raw] of Object.entries(value)) {
    if (!isRecord(raw) || typeof raw.type !== 'string') throw new Error('HPO search space response unavailable')
    if (!['const', 'int', 'double', 'log', 'categorical'].includes(raw.type)) throw new Error('HPO parameter type response unavailable')
    if (Object.keys(raw).some(key => !['type', 'minval', 'maxval', 'base', 'vals', 'val'].includes(key))) {
      throw new Error('HPO search space response unavailable')
    }
    const minval = raw.minval === undefined ? undefined : finiteNumber(raw.minval)
    const maxval = raw.maxval === undefined ? undefined : finiteNumber(raw.maxval)
    const base = raw.base === undefined ? undefined : finiteNumber(raw.base)
    if (raw.type === 'const' && (raw.val === undefined || raw.val === null)) throw new Error('HPO fixed value response unavailable')
    if (raw.minval !== undefined && minval === undefined) throw new Error('HPO search space response unavailable')
    if (raw.maxval !== undefined && maxval === undefined) throw new Error('HPO search space response unavailable')
    if (raw.base !== undefined && base === undefined) throw new Error('HPO search space response unavailable')
    if (raw.vals !== undefined && (!Array.isArray(raw.vals) || !raw.vals.every(item => typeof item === 'string' || typeof item === 'number' || typeof item === 'boolean'))) {
      throw new Error('HPO search space response unavailable')
    }
    result[name] = {
      type: raw.type,
      ...(raw.val === undefined ? {} : { val: raw.val }),
      ...(minval === undefined ? {} : { minval }),
      ...(maxval === undefined ? {} : { maxval }),
      ...(base === undefined ? {} : { base }),
      ...(raw.vals === undefined ? {} : { vals: raw.vals as Array<string | number | boolean> }),
    }
  }
  return result
}

function parseStudy(value: unknown): HpoStudy {
  if (!isRecord(value)) throw new Error('HPO study response unavailable')
  const requiredStrings = ['id', 'project_id', 'experiment_id', 'name', 'strategy', 'objective_metric', 'direction', 'state']
  if (requiredStrings.some(key => typeof value[key] !== 'string')) throw new Error('HPO study response unavailable')
  if (!isFiniteInteger(value.max_trials, 1) || !isFiniteInteger(value.max_concurrent_trials, 1)) {
    throw new Error('HPO study response unavailable')
  }
  const integerKeys = ['asha_num_rungs', 'asha_divisor', 'asha_rung_interval']
  if (integerKeys.some(key => !isFiniteInteger(value[key], 1))) throw new Error('HPO study response unavailable')
  if (!isRecord(value.job_template)) throw new Error('HPO study response unavailable')
  const allowedKeys = new Set([
    'id', 'project_id', 'experiment_id', 'name', 'strategy', 'objective_metric', 'direction',
    'max_trials', 'max_concurrent_trials', 'max_total_gpu_hours', 'state', 'search_space',
    'job_template', 'asha_num_rungs', 'asha_divisor', 'asha_rung_interval', 'created_by_user_id',
    'created_at', 'updated_at', 'trial_count', 'completed_trial_count', 'best_objective_value', 'best_trial_no', 'approval_id',
  ])
  if (Object.keys(value).some(key => !allowedKeys.has(key))) throw new Error('HPO study response unavailable')
  if (value.max_total_gpu_hours !== undefined && typeof value.max_total_gpu_hours !== 'string') throw new Error('HPO study response unavailable')
  if (value.created_by_user_id !== undefined && !isFiniteInteger(value.created_by_user_id)) throw new Error('HPO study response unavailable')
  if (value.trial_count !== undefined && !isFiniteInteger(value.trial_count)) throw new Error('HPO study response unavailable')
  if (value.completed_trial_count !== undefined && !isFiniteInteger(value.completed_trial_count)) throw new Error('HPO study response unavailable')
  if (value.best_trial_no !== undefined && value.best_trial_no !== null && !isFiniteInteger(value.best_trial_no, 1)) throw new Error('HPO study response unavailable')
  if (value.best_objective_value !== undefined && value.best_objective_value !== null && typeof value.best_objective_value !== 'string') throw new Error('HPO study response unavailable')
  if (value.approval_id !== undefined && typeof value.approval_id !== 'string') throw new Error('HPO study response unavailable')
  return {
    id: value.id as string,
    project_id: value.project_id as string,
    experiment_id: value.experiment_id as string,
    name: value.name as string,
    strategy: value.strategy as string,
    objective_metric: value.objective_metric as string,
    direction: value.direction as string,
    max_trials: value.max_trials as number,
    max_concurrent_trials: value.max_concurrent_trials as number,
    max_total_gpu_hours: value.max_total_gpu_hours as string | undefined,
    state: value.state as string,
    search_space: parseSearchSpace(value.search_space),
    job_template: value.job_template,
    asha_num_rungs: value.asha_num_rungs as number,
    asha_divisor: value.asha_divisor as number,
    asha_rung_interval: value.asha_rung_interval as number,
    created_by_user_id: value.created_by_user_id as number | undefined,
    created_at: optionalNullableString(value.created_at) ?? null,
    updated_at: optionalNullableString(value.updated_at) ?? null,
    trial_count: value.trial_count as number | undefined,
    completed_trial_count: value.completed_trial_count as number | undefined,
    best_objective_value: value.best_objective_value as string | null | undefined,
    best_trial_no: value.best_trial_no as number | null | undefined,
    approval_id: value.approval_id as string | undefined,
  }
}

function parseTrial(value: unknown): HpoTrial {
  if (!isRecord(value)) throw new Error('HPO trial response unavailable')
  if (
    typeof value.id !== 'string' || typeof value.study_id !== 'string' || typeof value.project_id !== 'string' ||
    !isFiniteInteger(value.trial_no, 0) || typeof value.state !== 'string' || !isRecord(value.params)
  ) throw new Error('HPO trial response unavailable')
  const allowedKeys = new Set([
    'id', 'study_id', 'project_id', 'trial_no', 'params', 'state', 'job_id', 'objective_value',
    'rung', 'pruned', 'failure_type', 'failure_code', 'created_at', 'updated_at',
  ])
  if (Object.keys(value).some(key => !allowedKeys.has(key))) throw new Error('HPO trial response unavailable')
  if (value.objective_value !== undefined && value.objective_value !== null && typeof value.objective_value !== 'string' && typeof value.objective_value !== 'number') throw new Error('HPO trial response unavailable')
  if (value.rung !== undefined && !isFiniteInteger(value.rung)) throw new Error('HPO trial response unavailable')
  if (value.pruned !== undefined && typeof value.pruned !== 'boolean') throw new Error('HPO trial response unavailable')
  if (value.job_id !== undefined && typeof value.job_id !== 'string') throw new Error('HPO trial response unavailable')
  return {
    id: value.id,
    study_id: value.study_id,
    project_id: value.project_id,
    trial_no: value.trial_no,
    state: value.state,
    params: value.params,
    objective_value: value.objective_value as number | string | null | undefined,
    job_id: value.job_id as string | undefined,
    rung: value.rung as number | undefined,
    pruned: value.pruned as boolean | undefined,
    failure_type: optionalNullableString(value.failure_type) ?? undefined,
    failure_code: optionalNullableString(value.failure_code) ?? undefined,
    created_at: optionalNullableString(value.created_at) ?? null,
    updated_at: optionalNullableString(value.updated_at) ?? null,
  }
}

export function parseHpoStudies(value: unknown): HpoStudy[] {
  if (!Array.isArray(value)) throw new Error('HPO study response unavailable')
  return value.map(parseStudy)
}

export function parseHpoStudy(value: unknown): HpoStudy {
  return parseStudy(value)
}

export function parseHpoTrials(value: unknown): HpoTrial[] {
  if (!Array.isArray(value)) throw new Error('HPO trial response unavailable')
  return value.map(parseTrial)
}
