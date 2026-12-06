import type {
  DownloadUrlResponse,
  ModelAlias,
  ModelCard,
  ModelMetricValue,
  ModelRegistryLatestVersionSummary,
  ModelRegistrySourceArtifactOption,
  ModelRegistrySourceJobOption,
  ModelSignature,
  ModelVersionContext,
  ModelVersion,
  PromotionRequest,
  RegisteredModel,
  TensorSpec,
} from '../types/modelRegistry.ts'

type JsonRecord = Record<string, unknown>

const MODEL_VISIBILITIES = new Set<RegisteredModel['visibility']>(['private', 'project', 'public'])
const MODEL_STAGES = new Set(['none', 'dev', 'staging', 'prod', 'archived'])
const MODEL_STATUSES = new Set(['draft', 'pending_review', 'approved', 'rejected', 'archived'])
const PROMOTION_STATES = new Set(['pending', 'approved', 'rejected', 'expired', 'unavailable'])

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function hasKey(record: JsonRecord, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(record, key)
}

function hasOnlyKnownKeys(record: JsonRecord, keys: ReadonlySet<string>): boolean {
  return Object.keys(record).every(key => keys.has(key))
}

function isOptionalString(record: JsonRecord, key: string): boolean {
  return !hasKey(record, key) || typeof record[key] === 'string'
}

function isOptionalNullableString(record: JsonRecord, key: string): boolean {
  return !hasKey(record, key) || typeof record[key] === 'string' || record[key] === null
}

function isOptionalInteger(record: JsonRecord, key: string): boolean {
  return !hasKey(record, key) || (typeof record[key] === 'number' && Number.isInteger(record[key]))
}

function isOptionalRecord(record: JsonRecord, key: string): boolean {
  return !hasKey(record, key) || isRecord(record[key])
}

function isOptionalNullableRecord(record: JsonRecord, key: string): boolean {
  return !hasKey(record, key) || record[key] === null || isRecord(record[key])
}

function isMetricValue(value: unknown): value is ModelMetricValue {
  return value === null || typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'
}

const SOURCE_RUN_KEYS = new Set(['id', 'name', 'status', 'framework', 'source', 'job_id', 'created_at'])
const SOURCE_JOB_KEYS = new Set(['id', 'state', 'experiment_id', 'experiment_name', 'entrypoint', 'submitted_at'])
const SOURCE_DATASET_KEYS = new Set(['id', 'dataset_id', 'name', 'version', 'content_hash'])
const SOURCE_ENVIRONMENT_KEYS = new Set(['id', 'preset_id', 'name', 'version', 'kind', 'image'])
const SOURCE_CODE_KEYS = new Set(['id', 'source_kind', 'label', 'branch', 'ref', 'status'])
const ARTIFACT_KEYS = new Set(['id', 'name', 'artifact_type', 'size_bytes', 'sha256', 'content_type', 'status', 'created_at'])
const EVALUATION_KEYS = new Set(['id', 'evaluator', 'dataset_version_id', 'metrics', 'status', 'summary', 'created_at'])
const SOURCE_KEYS = new Set(['run', 'job', 'dataset', 'environment', 'code_snapshot'])
const CONTEXT_KEYS = new Set(['source', 'artifact', 'evaluations'])
const LATEST_VERSION_KEYS = new Set(['version', 'stage', 'status', 'source_run_name', 'metrics'])

function isSourceRun(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, SOURCE_RUN_KEYS)) return false
  return typeof value.id === 'string' && typeof value.name === 'string' && typeof value.status === 'string' &&
    typeof value.framework === 'string' && typeof value.source === 'string' &&
    isOptionalNullableString(value, 'job_id') && isOptionalNullableString(value, 'created_at')
}

function isSourceJob(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, SOURCE_JOB_KEYS)) return false
  return typeof value.id === 'string' && typeof value.state === 'string' &&
    typeof value.experiment_id === 'string' && typeof value.experiment_name === 'string' &&
    typeof value.entrypoint === 'string' &&
    isOptionalNullableString(value, 'submitted_at')
}

function isSourceDataset(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, SOURCE_DATASET_KEYS)) return false
  return typeof value.id === 'string' && typeof value.dataset_id === 'string' &&
    typeof value.name === 'string' && typeof value.version === 'string' && typeof value.content_hash === 'string'
}

function isSourceEnvironment(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, SOURCE_ENVIRONMENT_KEYS)) return false
  return typeof value.id === 'string' && typeof value.preset_id === 'string' && typeof value.name === 'string' &&
    typeof value.version === 'number' && Number.isInteger(value.version) && value.version >= 1 &&
    typeof value.kind === 'string' && typeof value.image === 'string'
}

function isSourceCodeSnapshot(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, SOURCE_CODE_KEYS)) return false
  return typeof value.id === 'string' && typeof value.source_kind === 'string' && typeof value.label === 'string' &&
    typeof value.branch === 'string' && typeof value.ref === 'string' && typeof value.status === 'string'
}

function isModelRegistryArtifact(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, ARTIFACT_KEYS)) return false
  return typeof value.id === 'string' && typeof value.name === 'string' && typeof value.artifact_type === 'string' &&
    typeof value.size_bytes === 'number' && Number.isInteger(value.size_bytes) && value.size_bytes >= 0 &&
    typeof value.sha256 === 'string' && typeof value.content_type === 'string' && typeof value.status === 'string' &&
    isOptionalNullableString(value, 'created_at')
}

function isModelRegistryEvaluation(value: unknown): boolean {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, EVALUATION_KEYS)) return false
  return typeof value.id === 'string' && typeof value.evaluator === 'string' &&
    isOptionalNullableString(value, 'dataset_version_id') && isRecord(value.metrics) &&
    Object.values(value.metrics).every(isMetricValue) && typeof value.status === 'string' &&
    typeof value.summary === 'string' && isOptionalNullableString(value, 'created_at')
}

function isModelVersionContext(value: unknown): value is ModelVersionContext {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, CONTEXT_KEYS) || !isRecord(value.source)) return false
  if (!hasOnlyKnownKeys(value.source, SOURCE_KEYS)) return false
  return (
    isOptionalNullableRecord(value.source, 'run') && (value.source.run === null || isSourceRun(value.source.run)) &&
    isOptionalNullableRecord(value.source, 'job') && (value.source.job === null || isSourceJob(value.source.job)) &&
    isOptionalNullableRecord(value.source, 'dataset') && (value.source.dataset === null || isSourceDataset(value.source.dataset)) &&
    isOptionalNullableRecord(value.source, 'environment') && (value.source.environment === null || isSourceEnvironment(value.source.environment)) &&
    isOptionalNullableRecord(value.source, 'code_snapshot') && (value.source.code_snapshot === null || isSourceCodeSnapshot(value.source.code_snapshot)) &&
    (value.artifact === null || isModelRegistryArtifact(value.artifact)) &&
    Array.isArray(value.evaluations) && value.evaluations.every(isModelRegistryEvaluation)
  )
}

function isModelRegistryLatestVersionSummary(value: unknown): value is ModelRegistryLatestVersionSummary {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, LATEST_VERSION_KEYS)) return false
  return typeof value.version === 'number' && Number.isInteger(value.version) && value.version >= 1 &&
    typeof value.stage === 'string' && MODEL_STAGES.has(value.stage) &&
    typeof value.status === 'string' && MODEL_STATUSES.has(value.status) &&
    isOptionalNullableString(value, 'source_run_name') && isRecord(value.metrics) &&
    Object.values(value.metrics).every(isMetricValue)
}

function isTensorSpec(value: unknown): value is TensorSpec {
  if (!isRecord(value) || typeof value.name !== 'string') return false
  if (!isOptionalString(value, 'dtype') || !isOptionalString(value, 'description')) return false
  if (!hasKey(value, 'shape')) return true
  if (!Array.isArray(value.shape)) return false
  return value.shape.every(dimension => dimension === null || (typeof dimension === 'number' && Number.isInteger(dimension) && dimension >= 0))
}

export function isRegisteredModel(value: unknown): value is RegisteredModel {
  if (!isRecord(value)) return false
  return (
    typeof value.id === 'string' && value.id.length > 0 &&
    typeof value.name === 'string' &&
    typeof value.description === 'string' &&
    typeof value.archived === 'boolean' &&
    typeof value.visibility === 'string' && MODEL_VISIBILITIES.has(value.visibility as RegisteredModel['visibility']) &&
    isOptionalString(value, 'project_id') &&
    (!hasKey(value, 'latest_version_number') || value.latest_version_number === null || (typeof value.latest_version_number === 'number' && Number.isInteger(value.latest_version_number) && value.latest_version_number >= 1)) &&
    (!hasKey(value, 'latest_version') || value.latest_version === null || isModelRegistryLatestVersionSummary(value.latest_version)) &&
    isOptionalInteger(value, 'owner_user_id') &&
    isOptionalString(value, 'owner_display_name') &&
    isOptionalNullableString(value, 'created_at') &&
    isOptionalNullableString(value, 'updated_at')
  )
}

export function isModelVersion(value: unknown): value is ModelVersion {
  if (!isRecord(value)) return false
  return (
    typeof value.id === 'string' && value.id.length > 0 &&
    typeof value.registered_model_id === 'string' && value.registered_model_id.length > 0 &&
    typeof value.version === 'number' && Number.isInteger(value.version) && value.version >= 1 &&
    typeof value.stage === 'string' && MODEL_STAGES.has(value.stage) &&
    typeof value.status === 'string' && MODEL_STATUSES.has(value.status) &&
    typeof value.description === 'string' &&
    typeof value.object_key === 'string' &&
    isOptionalString(value, 'project_id') &&
    isOptionalString(value, 'source_run_id') &&
    isOptionalString(value, 'source_job_id') &&
    isOptionalString(value, 'source_artifact_id') &&
    isOptionalString(value, 'source_model_version_id') &&
    isOptionalRecord(value, 'lineage') &&
    (!hasKey(value, 'context') || isModelVersionContext(value.context)) &&
    isOptionalInteger(value, 'created_by_user_id') &&
    isOptionalNullableString(value, 'created_at') &&
    isOptionalNullableString(value, 'updated_at')
  )
}

function parseStringList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
}

function parsePaginatedList(value: unknown): JsonRecord[] {
  if (!isRecord(value) || !Array.isArray(value.list)) throw new Error('分页数据不可用')
  const records = value.list.filter(isRecord)
  if (records.length !== value.list.length) throw new Error('分页数据不可用')
  return records
}

export function parseModelRegistrySourceJobs(value: unknown): ModelRegistrySourceJobOption[] {
  return parsePaginatedList(value).map(record => {
    if (
      typeof record.id !== 'string' || typeof record.state !== 'string' ||
      typeof record.experiment_id !== 'string' || typeof record.entrypoint !== 'string' ||
      typeof record.env_preset_version_label !== 'string' || typeof record.code_snapshot_label !== 'string'
    ) throw new Error('来源任务数据不可用')
    return {
      id: record.id,
      state: record.state,
      experiment_id: record.experiment_id,
      entrypoint: record.entrypoint,
      env_preset_version_label: record.env_preset_version_label,
      code_snapshot_label: record.code_snapshot_label,
      dataset_version_labels: parseStringList(record.dataset_version_labels),
      submitted_at: record.submitted_at === null || typeof record.submitted_at === 'string'
        ? record.submitted_at
        : null,
    }
  })
}

export function parseModelRegistrySourceArtifacts(value: unknown): ModelRegistrySourceArtifactOption[] {
  return parsePaginatedList(value).map(record => {
    if (
      typeof record.id !== 'string' || typeof record.name !== 'string' ||
      typeof record.artifact_type !== 'string' || typeof record.size_bytes !== 'number' ||
      !Number.isInteger(record.size_bytes) || record.size_bytes < 0
    ) throw new Error('来源制品数据不可用')
    return {
      id: record.id,
      name: record.name || record.artifact_type,
      artifact_type: record.artifact_type,
      size_bytes: record.size_bytes,
    }
  })
}

export function isModelAlias(value: unknown): value is ModelAlias {
  if (!isRecord(value)) return false
  return (
    typeof value.id === 'string' && value.id.length > 0 &&
    typeof value.registered_model_id === 'string' && value.registered_model_id.length > 0 &&
    typeof value.alias === 'string' && value.alias.length > 0 &&
    typeof value.version_id === 'string' && value.version_id.length > 0 &&
    isOptionalString(value, 'project_id') &&
    isOptionalInteger(value, 'updated_by_user_id') &&
    isOptionalNullableString(value, 'created_at') &&
    isOptionalNullableString(value, 'updated_at')
  )
}

const SIGNATURE_KEYS = new Set([
  'id', 'version_id', 'project_id', 'inputs', 'outputs', 'params',
  'examples_artifact_id', 'created_by_user_id', 'created_at', 'updated_at',
])

export function isModelSignature(value: unknown): value is ModelSignature {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, SIGNATURE_KEYS)) return false
  if (!isOptionalString(value, 'id') || !isOptionalString(value, 'version_id') || !isOptionalString(value, 'project_id')) return false
  if (!isOptionalString(value, 'examples_artifact_id') || !isOptionalInteger(value, 'created_by_user_id')) return false
  if (!isOptionalNullableString(value, 'created_at') || !isOptionalNullableString(value, 'updated_at')) return false
  if (hasKey(value, 'inputs') && (!Array.isArray(value.inputs) || !value.inputs.every(isTensorSpec))) return false
  if (hasKey(value, 'outputs') && (!Array.isArray(value.outputs) || !value.outputs.every(isTensorSpec))) return false
  return !hasKey(value, 'params') || isRecord(value.params)
}

const CARD_KEYS = new Set([
  'id', 'version_id', 'project_id', 'body_md', 'risks', 'intended_use',
  'limitations', 'updated_by_user_id', 'created_at', 'updated_at',
])

function isRecordArray(value: unknown): value is Array<JsonRecord> {
  return Array.isArray(value) && value.every(isRecord)
}

export function isModelCard(value: unknown): value is ModelCard {
  if (!isRecord(value) || !hasOnlyKnownKeys(value, CARD_KEYS)) return false
  if (!isOptionalString(value, 'id') || !isOptionalString(value, 'version_id') || !isOptionalString(value, 'project_id')) return false
  if (!isOptionalString(value, 'body_md') || !isOptionalRecord(value, 'intended_use')) return false
  if (!isOptionalInteger(value, 'updated_by_user_id')) return false
  if (!isOptionalNullableString(value, 'created_at') || !isOptionalNullableString(value, 'updated_at')) return false
  if (hasKey(value, 'risks') && !isRecordArray(value.risks)) return false
  return !hasKey(value, 'limitations') || isRecordArray(value.limitations)
}

export function isPromotionRequest(value: unknown): value is PromotionRequest {
  if (!isRecord(value)) return false
  return (
    typeof value.id === 'string' && value.id.length > 0 &&
    typeof value.version_id === 'string' && value.version_id.length > 0 &&
    typeof value.registered_model_id === 'string' && value.registered_model_id.length > 0 &&
    typeof value.from_stage === 'string' && MODEL_STAGES.has(value.from_stage) &&
    typeof value.to_stage === 'string' && MODEL_STAGES.has(value.to_stage) &&
    typeof value.state === 'string' && PROMOTION_STATES.has(value.state) &&
    typeof value.reason === 'string' &&
    isOptionalInteger(value, 'requested_by_user_id') &&
    isOptionalInteger(value, 'approved_by_user_id') &&
    isOptionalString(value, 'project_id') &&
    isOptionalString(value, 'approval_id') &&
    isOptionalString(value, 'idempotency_key') &&
    isOptionalNullableString(value, 'resolved_at') &&
    isOptionalNullableString(value, 'created_at') &&
    isOptionalNullableString(value, 'updated_at')
  )
}

export function isDownloadUrlResponse(value: unknown): value is DownloadUrlResponse {
  if (!isRecord(value)) return false
  return (
    typeof value.download_url === 'string' && value.download_url.length > 0 &&
    typeof value.object_key === 'string' &&
    typeof value.expires_seconds === 'number' && Number.isInteger(value.expires_seconds) && value.expires_seconds > 0
  )
}

export function parseDownloadUrlResponse(value: unknown): DownloadUrlResponse {
  if (!isDownloadUrlResponse(value)) throw new Error('invalid model download response')
  const url = new URL(value.download_url)
  if (url.protocol !== 'https:' && url.protocol !== 'http:') throw new Error('invalid model download protocol')
  return value
}

export function parseRegisteredModels(value: unknown): RegisteredModel[] {
  return parseArray(value, isRegisteredModel, 'model registry')
}

export function parseModelVersions(value: unknown): ModelVersion[] {
  return parseArray(value, isModelVersion, 'model versions')
}

export function parseModelAliases(value: unknown): ModelAlias[] {
  return parseArray(value, isModelAlias, 'model aliases')
}

export function parsePromotionRequests(value: unknown): PromotionRequest[] {
  return parseArray(value, isPromotionRequest, 'promotion requests')
}

export function parseModelVersion(value: unknown): ModelVersion {
  if (!isModelVersion(value)) throw new Error('invalid model version response')
  return value
}

export function parseModelSignature(value: unknown): ModelSignature {
  if (!isModelSignature(value) || Object.keys(value).length === 0) throw new Error('invalid model signature response')
  return value
}

export function parseOptionalModelSignature(value: unknown): ModelSignature | null {
  if (!isRecord(value) || Object.keys(value).length === 0) return null
  return parseModelSignature(value)
}

export function parseModelCard(value: unknown): ModelCard {
  if (!isModelCard(value) || Object.keys(value).length === 0) throw new Error('invalid model card response')
  return value
}

export function parseOptionalModelCard(value: unknown): ModelCard | null {
  if (!isRecord(value) || Object.keys(value).length === 0) return null
  return parseModelCard(value)
}

export function parsePromotionOrVersion(value: unknown): ModelVersion | PromotionRequest {
  if (isModelVersion(value) || isPromotionRequest(value)) return value
  throw new Error('invalid model transition response')
}

export type TransitionOutcomeKind = 'stage-updated' | 'promotion-submitted' | 'promotion-already-rejected'

// 直接阶段转换返回版本对象；高风险转换（staging→prod）返回晋级请求。
// 后端按幂等键 upsert 晋级请求：对“已拒绝”的请求再次触发同一转换时，
// 返回既有 rejected 行而不是新建请求，UI 不得把该重放误报为提交成功。
export function classifyTransitionResponse(value: unknown): TransitionOutcomeKind {
  const parsed = parsePromotionOrVersion(value)
  if (isPromotionRequest(parsed)) {
    return parsed.state === 'rejected' ? 'promotion-already-rejected' : 'promotion-submitted'
  }
  return 'stage-updated'
}

function parseArray<T>(value: unknown, guard: (item: unknown) => item is T, label: string): T[] {
  if (!Array.isArray(value) || !value.every(guard)) throw new Error(`invalid ${label} response`)
  return value
}
