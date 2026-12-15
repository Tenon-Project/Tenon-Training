import type {
  PipelineConditional,
  PipelineDetail,
  PipelineEdge,
  PipelineGpuRequest,
  PipelineJobSpec,
  PipelineListItem,
  PipelineRunSummary,
  PipelineRunDetail,
  PipelineRunTrigger,
  PipelineRunInputs,
  PipelineStepRunDetail,
  PipelineLineage,
  PipelineLineageArtifact,
  PipelineLineageEdge,
  PipelineLineageNode,
  PipelineStep,
  PipelineStepContract,
  PipelineValidationIssue,
  PipelineValidationResult,
} from '../types/pipeline.ts'

type UnknownRecord = Record<string, unknown>

export class PipelineContractError extends Error {
  readonly fields: readonly string[]

  constructor(message: string, fields: readonly string[] = []) {
    super(message)
    this.name = 'PipelineContractError'
    this.fields = fields
  }
}

export function isPipelineContractError(error: unknown): error is PipelineContractError {
  return error instanceof PipelineContractError
}

function record(value: unknown, message: string): UnknownRecord {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new PipelineContractError(message)
  return value as UnknownRecord
}

function keys(value: UnknownRecord, allowed: readonly string[], message: string): void {
  const allowedSet = new Set(allowed)
  const extra = Object.keys(value).filter(key => !allowedSet.has(key))
  if (extra.length) throw new PipelineContractError(`${message}: ${extra.join(', ')}`, extra)
}

/** 返回不在 allowlist 中的键；用于后端契约漂移的降级告警（不阻断页面）。 */
function unknownKeys(value: UnknownRecord, allowed: readonly string[]): string[] {
  const allowedSet = new Set(allowed)
  return Object.keys(value).filter(key => !allowedSet.has(key))
}

function requiredString(value: UnknownRecord, key: string, message: string): string {
  if (typeof value[key] !== 'string' || !value[key]) throw new PipelineContractError(message, [key])
  return value[key] as string
}

function nullableString(value: UnknownRecord, key: string, message: string): string | null {
  if (value[key] !== null && typeof value[key] !== 'string') throw new PipelineContractError(message, [key])
  return value[key] as string | null
}

function optionalNullableString(value: UnknownRecord, key: string, message: string): string | null | undefined {
  if (value[key] === undefined) return undefined
  return nullableString(value, key, message)
}

function requiredNumber(value: UnknownRecord, key: string, message: string): number {
  if (typeof value[key] !== 'number' || !Number.isFinite(value[key])) throw new Error(message)
  return value[key] as number
}

function requiredBoolean(value: UnknownRecord, key: string, message: string): boolean {
  if (typeof value[key] !== 'boolean') throw new Error(message)
  return value[key] as boolean
}

function optionalString(value: UnknownRecord, key: string, message: string): string | undefined {
  if (value[key] === undefined) return undefined
  if (typeof value[key] !== 'string') throw new Error(message)
  return value[key] as string
}

function optionalNumber(value: UnknownRecord, key: string, message: string): number | undefined {
  if (value[key] === undefined) return undefined
  if (typeof value[key] !== 'number' || !Number.isFinite(value[key])) throw new Error(message)
  return value[key] as number
}

function stringList(value: unknown, message: string): string[] {
  if (!Array.isArray(value) || value.some(item => typeof item !== 'string')) throw new Error(message)
  return value as string[]
}

function stringMap(value: unknown, message: string): Record<string, string> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error(message)
  const result: Record<string, string> = {}
  for (const [key, item] of Object.entries(value as UnknownRecord)) {
    if (typeof item !== 'string') throw new Error(message)
    result[key] = item
  }
  return result
}

function parseJobSpec(value: unknown): Record<string, unknown> {
  const item = record(value, '流水线步骤任务配置无效')
  const specUnknown = unknownKeys(item, [
    'env_preset_version_id', 'dataset_version_ids', 'entrypoint', 'args',
    'env_vars', 'secret_refs', 'working_dir', 'gpu_request', 'node_constraint', 'priority',
    'timeout_seconds', 'max_runtime_seconds', 'repro_bundle_input', 'retry_policy', 'outputs', 'inputs',
  ])
  if (specUnknown.length > 0) {
    // 后端契约漂移（如存量行的 code_snapshot_id）不应导致页面不可用：告警并忽略
    console.warn(`[pipeline] 流水线步骤任务配置包含未知字段，已忽略: ${specUnknown.join(', ')}`)
  }
  const result: PipelineJobSpec = {}
  const envPresetVersionId = optionalString(item, 'env_preset_version_id', '环境版本引用无效')
  if (envPresetVersionId !== undefined) result.env_preset_version_id = envPresetVersionId
  if (item.dataset_version_ids !== undefined) result.dataset_version_ids = stringList(item.dataset_version_ids, '数据集版本引用无效')
  const entrypoint = optionalString(item, 'entrypoint', '启动入口无效')
  if (entrypoint !== undefined) result.entrypoint = entrypoint
  if (item.args !== undefined) result.args = stringList(item.args, '启动参数无效')
  if (item.env_vars !== undefined) result.env_vars = stringMap(item.env_vars, '环境变量无效')
  if (item.secret_refs !== undefined) result.secret_refs = stringList(item.secret_refs, 'Secret 引用无效')
  const workingDir = optionalString(item, 'working_dir', '工作目录无效')
  if (workingDir !== undefined) result.working_dir = workingDir
  if (item.gpu_request !== undefined) {
    const gpu = record(item.gpu_request, 'GPU 请求无效')
    keys(gpu, ['count', 'kind', 'vendor', 'min_memory_gb', 'mig_profile', 'model'], 'GPU 请求包含未知字段')
    const request: PipelineGpuRequest = {
      count: optionalNumber(gpu, 'count', 'GPU 数量无效') ?? 1,
      kind: optionalString(gpu, 'kind', 'GPU 类型无效') || 'gpu',
      vendor: optionalString(gpu, 'vendor', 'GPU 厂商无效') || '',
      min_memory_gb: optionalNumber(gpu, 'min_memory_gb', '最低显存无效') ?? 0,
    }
    const migProfile = optionalString(gpu, 'mig_profile', 'MIG 配置无效')
    if (migProfile !== undefined) request.mig_profile = migProfile
    const model = optionalString(gpu, 'model', 'GPU 型号无效')
    if (model !== undefined) request.model = model
    result.gpu_request = request
  }
  if (item.node_constraint !== undefined) result.node_constraint = record(item.node_constraint, '节点约束无效')
  for (const key of ['priority', 'timeout_seconds', 'max_runtime_seconds']) {
    const number = optionalNumber(item, key, `${key} 无效`)
    if (number !== undefined) result[key as 'priority' | 'timeout_seconds' | 'max_runtime_seconds'] = number
  }
  if (item.repro_bundle_input !== undefined) result.repro_bundle_input = record(item.repro_bundle_input, '复现包输入无效')
  if (item.retry_policy !== undefined) result.retry_policy = record(item.retry_policy, '重试策略无效')
  if (item.outputs !== undefined) {
    if (!Array.isArray(item.outputs)) throw new Error('产出物配置无效')
    result.outputs = item.outputs.map(value => {
      const output = record(value, '产出物配置无效')
      keys(output, ['name', 'path', 'type', 'required'], '产出物配置包含未知字段')
      const type = output.type
      if (type !== 'model' && type !== 'checkpoint' && type !== 'metric' && type !== 'archive' && type !== 'other') {
        throw new Error('产出物类型无效')
      }
      return {
        type,
        name: requiredString(output, 'name', '产出物名称无效'),
        path: requiredString(output, 'path', '产出物路径无效'),
        required: requiredBoolean(output, 'required', '必需产物标记无效'),
      }
    })
  }
  if (item.inputs !== undefined) {
    if (!Array.isArray(item.inputs)) throw new Error('输入产物配置无效')
    result.inputs = item.inputs.map(value => {
      const input = record(value, '输入产物配置无效')
      keys(input, ['from_step_key', 'output_name', 'path'], '输入产物配置包含未知字段')
      return {
        from_step_key: requiredString(input, 'from_step_key', '上游步骤无效'),
        output_name: requiredString(input, 'output_name', '上游产物名称无效'),
        path: requiredString(input, 'path', '输入产物路径无效'),
      }
    })
  }
  return { ...result }
}

const LIST_KEYS = [
  'pipeline_id', 'project_id', 'name', 'description', 'version', 'is_valid', 'validation_error',
  'ready_to_run', 'created_at', 'updated_at', 'step_count', 'trigger_mode', 'latest_run_state', 'latest_run_at', 'owner_name',
] as const

export function parsePipelineListItem(value: unknown): PipelineListItem {
  const item = record(value, '流水线列表响应不可用')
  keys(item, LIST_KEYS, '流水线列表包含未知字段')
  const triggerMode = requiredString(item, 'trigger_mode', '流水线触发方式无效')
  if (triggerMode !== 'manual') throw new Error('流水线触发方式无效')
  return {
    pipeline_id: requiredString(item, 'pipeline_id', '流水线 ID 无效'),
    project_id: requiredString(item, 'project_id', '项目 ID 无效'),
    name: requiredString(item, 'name', '流水线名称无效'),
    description: typeof item.description === 'string' ? item.description : (() => { throw new Error('流水线描述无效') })(),
    version: requiredNumber(item, 'version', '流水线版本无效'),
    is_valid: requiredBoolean(item, 'is_valid', '流水线状态无效'),
    validation_error: nullableString(item, 'validation_error', '流水线校验错误无效'),
    ready_to_run: requiredBoolean(item, 'ready_to_run', '流水线可运行状态无效'),
    created_at: nullableString(item, 'created_at', '流水线创建时间无效'),
    updated_at: nullableString(item, 'updated_at', '流水线更新时间无效'),
    step_count: requiredNumber(item, 'step_count', '流水线步骤数无效'),
    trigger_mode: 'manual',
    latest_run_state: nullableString(item, 'latest_run_state', '最近运行状态无效'),
    latest_run_at: nullableString(item, 'latest_run_at', '最近运行时间无效'),
    owner_name: typeof item.owner_name === 'string' ? item.owner_name : (() => { throw new Error('流水线负责人无效') })(),
  }
}

export function parsePipelineList(value: unknown): PipelineListItem[] {
  const response = record(value, '流水线列表响应不可用')
  keys(response, ['list', 'maxPage', 'currentPage'], '流水线列表响应包含未知字段')
  if (!Array.isArray(response.list)) throw new Error('流水线列表响应不可用')
  return response.list.map(parsePipelineListItem)
}

function parseStep(value: unknown): PipelineStep {
  const item = record(value, '流水线步骤响应不可用')
  keys(item, ['step_id', 'step_key', 'name', 'description', 'job_spec_json', 'retry_limit', 'order_index'], '流水线步骤包含未知字段')
  const jobSpec = parseJobSpec(item.job_spec_json)
  return {
    step_id: requiredString(item, 'step_id', '流水线步骤 ID 无效'),
    step_key: requiredString(item, 'step_key', '流水线步骤标识无效'),
    name: requiredString(item, 'name', '流水线步骤名称无效'),
    description: typeof item.description === 'string' ? item.description : (() => { throw new Error('流水线步骤描述无效') })(),
    job_spec_json: jobSpec,
    retry_limit: requiredNumber(item, 'retry_limit', '流水线步骤重试次数无效'),
    order_index: requiredNumber(item, 'order_index', '流水线步骤顺序无效'),
  }
}

export function parsePipelineContracts(value: unknown): PipelineStepContract[] {
  if (!Array.isArray(value)) throw new Error('步骤契约响应不可用')
  return value.map((raw, index) => {
    const item = record(raw, `步骤契约[${index}]响应不可用`)
    keys(item, ['contract_id', 'contract_type', 'name', 'schema_json', 'artifact_uri_pattern', 'required'], `步骤契约[${index}]包含未知字段`)
    const contractType = requiredString(item, 'contract_type', `步骤契约[${index}]类型无效`)
    if (contractType !== 'input' && contractType !== 'output') throw new Error(`步骤契约[${index}]类型无效`)
    return {
      contract_id: requiredString(item, 'contract_id', `步骤契约[${index}] ID 无效`),
      contract_type: contractType,
      name: requiredString(item, 'name', `步骤契约[${index}]名称无效`),
      schema_json: record(item.schema_json, `步骤契约[${index}] Schema 无效`),
      artifact_uri_pattern: typeof item.artifact_uri_pattern === 'string' ? item.artifact_uri_pattern : (() => { throw new Error(`步骤契约[${index}]产物模式无效`) })(),
      required: requiredBoolean(item, 'required', `步骤契约[${index}]必需标记无效`),
    }
  })
}

export function parsePipelineConditionals(value: unknown): PipelineConditional[] {
  if (!Array.isArray(value)) throw new Error('条件分支响应不可用')
  return value.map((raw, index) => {
    const item = record(raw, `条件分支[${index}]响应不可用`)
    keys(item, ['conditional_id', 'from_step_id', 'to_step_id', 'condition_expr', 'condition_type', 'priority'], `条件分支[${index}]包含未知字段`)
    const conditionType = requiredString(item, 'condition_type', `条件分支[${index}]类型无效`)
    if (!['expr', 'always', 'on_success', 'on_failure'].includes(conditionType)) throw new Error(`条件分支[${index}]类型无效`)
    return {
      conditional_id: requiredString(item, 'conditional_id', `条件分支[${index}] ID 无效`),
      from_step_id: requiredString(item, 'from_step_id', `条件分支[${index}]源步骤无效`),
      to_step_id: requiredString(item, 'to_step_id', `条件分支[${index}]目标步骤无效`),
      condition_expr: typeof item.condition_expr === 'string' ? item.condition_expr : (() => { throw new Error(`条件分支[${index}]表达式无效`) })(),
      condition_type: conditionType as PipelineConditional['condition_type'],
      priority: requiredNumber(item, 'priority', `条件分支[${index}]优先级无效`),
    }
  })
}

function parseValidationIssues(value: unknown, label: string): PipelineValidationIssue[] {
  if (!Array.isArray(value)) throw new Error(`${label}响应不可用`)
  return value.map((raw, index) => {
    const item = record(raw, `${label}[${index}]响应不可用`)
    keys(item, ['code', 'step_key', 'fields', 'from_step_key', 'output_name'], `${label}[${index}]包含未知字段`)
    const code = requiredString(item, 'code', `${label}[${index}]编码无效`)
    const stepKey = optionalString(item, 'step_key', `${label}[${index}]步骤标识无效`)
    const fields = item.fields === undefined ? undefined : stringList(item.fields, `${label}[${index}]字段无效`)
    const fromStep = optionalString(item, 'from_step_key', '上游步骤无效')
    const output = optionalString(item, 'output_name', '上游产物名称无效')
    return {
      code,
      ...(stepKey === undefined ? {} : { step_key: stepKey }),
      ...(fields === undefined ? {} : { fields }),
      ...(fromStep === undefined ? {} : { from_step_key: fromStep }),
      ...(output === undefined ? {} : { output_name: output }),
    }
  })
}

export function parsePipelineValidation(value: unknown): PipelineValidationResult {
  const item = record(value, '流水线校验响应不可用')
  keys(item, ['pipeline_id', 'is_valid', 'ready_to_run', 'errors', 'warnings', 'step_count', 'edge_count'], '流水线校验响应包含未知字段')
  return {
    pipeline_id: requiredString(item, 'pipeline_id', '流水线校验 ID 无效'),
    is_valid: requiredBoolean(item, 'is_valid', '流水线校验状态无效'),
    ready_to_run: requiredBoolean(item, 'ready_to_run', '流水线可运行状态无效'),
    errors: parseValidationIssues(item.errors, '流水线校验错误'),
    warnings: parseValidationIssues(item.warnings, '流水线校验警告'),
    step_count: requiredNumber(item, 'step_count', '流水线校验步骤数无效'),
    edge_count: requiredNumber(item, 'edge_count', '流水线校验依赖边数无效'),
  }
}

function parseEdge(value: unknown): PipelineEdge {
  const item = record(value, '流水线依赖边响应不可用')
  keys(item, ['edge_id', 'from_step_id', 'to_step_id'], '流水线依赖边包含未知字段')
  return {
    edge_id: requiredString(item, 'edge_id', '流水线依赖边 ID 无效'),
    from_step_id: requiredString(item, 'from_step_id', '流水线依赖边源步骤无效'),
    to_step_id: requiredString(item, 'to_step_id', '流水线依赖边目标步骤无效'),
  }
}

export function parsePipelineDetail(value: unknown): PipelineDetail {
  const item = record(value, '流水线详情响应不可用')
  keys(item, [...LIST_KEYS, 'steps', 'edges'], '流水线详情包含未知字段')
  const { steps, edges, ...listItem } = item
  const base = parsePipelineListItem(listItem)
  if (!Array.isArray(steps) || !Array.isArray(edges)) throw new Error('流水线拓扑响应不可用')
  return { ...base, steps: steps.map(parseStep), edges: edges.map(parseEdge) }
}

export function parsePipelineRuns(value: unknown): PipelineRunSummary[] {
  const rows = Array.isArray(value) ? value : (() => {
    const response = record(value, '流水线运行列表响应不可用')
    keys(response, ['list'], '流水线运行列表响应包含未知字段')
    if (!Array.isArray(response.list)) throw new Error('流水线运行列表响应不可用')
    return response.list
  })()
  return rows.map(raw => {
    const item = record(raw, '流水线运行响应不可用')
    keys(item, ['run_id', 'pipeline_id', 'project_id', 'experiment_id', 'state', 'started_at', 'finished_at', 'created_at'], '流水线运行包含未知字段')
    return {
      run_id: requiredString(item, 'run_id', '流水线运行 ID 无效'),
      pipeline_id: requiredString(item, 'pipeline_id', '流水线运行所属流水线无效'),
      project_id: requiredString(item, 'project_id', '流水线运行所属项目无效'),
      experiment_id: nullableString(item, 'experiment_id', '流水线运行实验无效'),
      state: requiredString(item, 'state', '流水线运行状态无效'),
      started_at: nullableString(item, 'started_at', '流水线运行开始时间无效'),
      finished_at: nullableString(item, 'finished_at', '流水线运行结束时间无效'),
      created_at: nullableString(item, 'created_at', '流水线运行创建时间无效'),
    }
  })
}

export function parsePipelineRunTrigger(value: unknown): PipelineRunTrigger {
  const item = record(value, '流水线运行创建响应不可用')
  keys(item, ['run_id', 'pipeline_id', 'state', 'entry_steps', 'total_steps', 'dispatched_jobs'], '流水线运行创建响应包含未知字段')
  return {
    run_id: requiredString(item, 'run_id', '流水线运行 ID 无效'),
    pipeline_id: requiredString(item, 'pipeline_id', '流水线运行所属流水线无效'),
    state: requiredString(item, 'state', '流水线运行状态无效'),
    entry_steps: stringList(item.entry_steps, '流水线入口步骤无效'),
    total_steps: requiredNumber(item, 'total_steps', '流水线步骤总数无效'),
    dispatched_jobs: item.dispatched_jobs === undefined ? [] : stringList(item.dispatched_jobs, '流水线入口派发任务无效'),
  }
}

function parseRunReferenceList(value: unknown, label: string): { label: string; step_name: string }[] {
  if (value === undefined) return []
  if (!Array.isArray(value)) throw new Error(`${label}响应不可用`)
  return value.map((raw, index) => {
    const item = record(raw, `${label}[${index}]响应不可用`)
    keys(item, ['label', 'step_name'], `${label}[${index}]包含未知字段`)
    return {
      label: requiredString(item, 'label', `${label}[${index}]标签无效`),
      step_name: requiredString(item, 'step_name', `${label}[${index}]步骤名无效`),
    }
  })
}

function parseRunInputs(value: unknown): PipelineRunInputs {
  if (value === undefined) {
    return { environments: [], datasets: [], secrets: [], entrypoints: [], gpu_requests: [] }
  }
  const item = record(value, '流水线运行输入响应不可用')
  const runUnknown = unknownKeys(item, ['environments', 'datasets', 'secrets', 'entrypoints', 'gpu_requests'])
  if (runUnknown.length > 0) {
    // 后端契约漂移（如旧版响应的 code_snapshots）不应导致页面不可用：告警并忽略
    console.warn(`[pipeline] 流水线运行输入包含未知字段，已忽略: ${runUnknown.join(', ')}`)
  }
  if (!Array.isArray(item.entrypoints) || item.entrypoints.some(entry => typeof entry !== 'string')) {
    throw new Error('流水线运行入口响应不可用')
  }
  if (!Array.isArray(item.gpu_requests)) throw new Error('流水线运行 GPU 请求响应不可用')
  const gpuRequests = item.gpu_requests.map((raw, index) => {
    const gpu = record(raw, `流水线运行 GPU 请求[${index}]响应不可用`)
    keys(gpu, ['count', 'vendor', 'min_memory_gb', 'step_name'], `流水线运行 GPU 请求[${index}]包含未知字段`)
    return {
      count: requiredNumber(gpu, 'count', `流水线运行 GPU 请求[${index}]卡数无效`),
      vendor: typeof gpu.vendor === 'string' ? gpu.vendor : (() => { throw new Error(`流水线运行 GPU 请求[${index}]厂商无效`) })(),
      min_memory_gb: requiredNumber(gpu, 'min_memory_gb', `流水线运行 GPU 请求[${index}]显存无效`),
      step_name: requiredString(gpu, 'step_name', `流水线运行 GPU 请求[${index}]步骤名无效`),
    }
  })
  return {
    environments: parseRunReferenceList(item.environments, '流水线运行环境'),
    datasets: parseRunReferenceList(item.datasets, '流水线运行数据集'),
    secrets: parseRunReferenceList(item.secrets, '流水线运行 Secret'),
    entrypoints: item.entrypoints,
    gpu_requests: gpuRequests,
  }
}

function parseStepRunDetail(value: unknown, index: number): PipelineStepRunDetail {
  const item = record(value, `流水线步骤运行[${index}]响应不可用`)
  keys(item, [
    'step_run_id', 'step_id', 'step_key', 'step_name', 'job_id', 'state', 'retry_attempt',
    'retry_limit', 'started_at', 'finished_at', 'error_message', 'duration_seconds',
  ], `流水线步骤运行[${index}]包含未知字段`)
  return {
    step_run_id: requiredString(item, 'step_run_id', `流水线步骤运行[${index}] ID 无效`),
    step_id: requiredString(item, 'step_id', `流水线步骤运行[${index}]步骤 ID 无效`),
    step_key: requiredString(item, 'step_key', `流水线步骤运行[${index}]标识无效`),
    step_name: requiredString(item, 'step_name', `流水线步骤运行[${index}]名称无效`),
    job_id: nullableString(item, 'job_id', `流水线步骤运行[${index}]任务 ID 无效`),
    state: requiredString(item, 'state', `流水线步骤运行[${index}]状态无效`),
    retry_attempt: requiredNumber(item, 'retry_attempt', `流水线步骤运行[${index}]重试次数无效`),
    retry_limit: item.retry_limit === null ? null : requiredNumber(item, 'retry_limit', `流水线步骤运行[${index}]重试上限无效`),
    started_at: nullableString(item, 'started_at', `流水线步骤运行[${index}]开始时间无效`),
    finished_at: nullableString(item, 'finished_at', `流水线步骤运行[${index}]结束时间无效`),
    error_message: typeof item.error_message === 'string' ? item.error_message : (() => { throw new Error(`流水线步骤运行[${index}]错误信息无效`) })(),
    duration_seconds: item.duration_seconds === null ? null : (item.duration_seconds === undefined ? null : requiredNumber(item, 'duration_seconds', `流水线步骤运行[${index}]耗时无效`)),
  }
}

export function parsePipelineRunDetail(value: unknown): PipelineRunDetail {
  const item = record(value, '流水线运行详情响应不可用')
  keys(item, [
    'run_id', 'pipeline_id', 'project_id', 'pipeline_name', 'pipeline_version', 'experiment_id',
    'state', 'started_at', 'finished_at', 'created_at', 'updated_at', 'triggered_by',
    'trigger_mode', 'error_message', 'duration_seconds', 'inputs', 'steps',
  ], '流水线运行详情包含未知字段')
  if (!Array.isArray(item.steps)) throw new Error('流水线步骤运行列表不可用')
  const triggerMode = item.trigger_mode === undefined ? 'manual' : item.trigger_mode
  if (triggerMode !== 'manual') throw new Error('流水线运行触发方式无效')
  const updatedAt = optionalNullableString(item, 'updated_at', '流水线运行更新时间无效')
  return {
    run_id: requiredString(item, 'run_id', '流水线运行 ID 无效'),
    pipeline_id: requiredString(item, 'pipeline_id', '流水线运行所属流水线无效'),
    project_id: requiredString(item, 'project_id', '流水线运行所属项目无效'),
    pipeline_name: requiredString(item, 'pipeline_name', '流水线名称无效'),
    pipeline_version: item.pipeline_version === null ? null : requiredNumber(item, 'pipeline_version', '流水线版本无效'),
    experiment_id: nullableString(item, 'experiment_id', '流水线运行实验无效'),
    state: requiredString(item, 'state', '流水线运行状态无效'),
    started_at: nullableString(item, 'started_at', '流水线运行开始时间无效'),
    finished_at: nullableString(item, 'finished_at', '流水线运行结束时间无效'),
    created_at: nullableString(item, 'created_at', '流水线运行创建时间无效'),
    ...(updatedAt === undefined ? {} : { updated_at: updatedAt }),
    ...(typeof item.triggered_by === 'string' ? { triggered_by: item.triggered_by } : {}),
    ...(item.trigger_mode === undefined ? {} : { trigger_mode: 'manual' as const }),
    ...(typeof item.error_message === 'string' ? { error_message: item.error_message } : {}),
    ...(item.duration_seconds === undefined || item.duration_seconds === null
      ? { duration_seconds: null }
      : { duration_seconds: requiredNumber(item, 'duration_seconds', '流水线运行耗时无效') }),
    inputs: parseRunInputs(item.inputs),
    steps: item.steps.map(parseStepRunDetail),
  }
}

function parseLineageNode(value: unknown, index: number): PipelineLineageNode {
  const item = record(value, `流水线血缘节点[${index}]响应不可用`)
  keys(item, ['id', 'type', 'step_key', 'name', 'label', 'order_index', 'retry_limit', 'artifact_type', 'object_key'], `流水线血缘节点[${index}]包含未知字段`)
  const type = requiredString(item, 'type', `流水线血缘节点[${index}]类型无效`)
  if (type !== 'step' && type !== 'artifact') throw new Error(`流水线血缘节点[${index}]类型无效`)
  return {
    id: requiredString(item, 'id', `流水线血缘节点[${index}] ID 无效`),
    type,
    ...(typeof item.step_key === 'string' ? { step_key: item.step_key } : {}),
    ...(typeof item.name === 'string' ? { name: item.name } : {}),
    ...(typeof item.label === 'string' ? { label: item.label } : {}),
    ...(typeof item.order_index === 'number' ? { order_index: item.order_index } : {}),
    ...(typeof item.retry_limit === 'number' ? { retry_limit: item.retry_limit } : {}),
    ...(typeof item.artifact_type === 'string' ? { artifact_type: item.artifact_type } : {}),
    ...(typeof item.object_key === 'string' ? { object_key: item.object_key } : {}),
  }
}

export function parsePipelineLineage(value: unknown): PipelineLineage {
  const item = record(value, '流水线血缘响应不可用')
  keys(item, ['pipeline_id', 'project_id', 'pipeline_name', 'nodes', 'edges', 'run_states', 'artifacts'], '流水线血缘响应包含未知字段')
  if (!Array.isArray(item.nodes) || !Array.isArray(item.edges) || !Array.isArray(item.artifacts)) throw new Error('流水线血缘数组响应不可用')
  const runStates = record(item.run_states, '流水线血缘状态响应不可用')
  const normalizedStates: PipelineLineage['run_states'] = {}
  for (const [stepId, raw] of Object.entries(runStates)) {
    const state = record(raw, `流水线血缘步骤状态 ${stepId} 响应不可用`)
    keys(state, ['state', 'job_id', 'retry_attempt'], `流水线血缘步骤状态 ${stepId} 包含未知字段`)
    normalizedStates[stepId] = {
      state: requiredString(state, 'state', '流水线血缘步骤状态无效'),
      job_id: nullableString(state, 'job_id', '流水线血缘任务 ID 无效'),
      retry_attempt: requiredNumber(state, 'retry_attempt', '流水线血缘重试次数无效'),
    }
  }
  const edges: PipelineLineageEdge[] = item.edges.map((raw, index) => {
    const edge = record(raw, `流水线血缘边[${index}]响应不可用`)
    keys(edge, ['from', 'to', 'type', 'condition_type', 'condition_expr', 'priority'], `流水线血缘边[${index}]包含未知字段`)
    return {
      from: requiredString(edge, 'from', `流水线血缘边[${index}]源节点无效`),
      to: requiredString(edge, 'to', `流水线血缘边[${index}]目标节点无效`),
      type: requiredString(edge, 'type', `流水线血缘边[${index}]类型无效`),
      ...(typeof edge.condition_type === 'string' ? { condition_type: edge.condition_type } : {}),
      ...(typeof edge.condition_expr === 'string' ? { condition_expr: edge.condition_expr } : {}),
      ...(typeof edge.priority === 'number' ? { priority: edge.priority } : {}),
    }
  })
  const artifacts: PipelineLineageArtifact[] = item.artifacts.map((raw, index) => {
    const artifact = record(raw, `流水线产物[${index}]响应不可用`)
    keys(artifact, ['step_id', 'artifact_id', 'artifact_type', 'name', 'size_bytes', 'object_key'], `流水线产物[${index}]包含未知字段`)
    return {
      step_id: requiredString(artifact, 'step_id', `流水线产物[${index}]步骤无效`),
      artifact_id: requiredString(artifact, 'artifact_id', `流水线产物[${index}] ID 无效`),
      artifact_type: requiredString(artifact, 'artifact_type', `流水线产物[${index}]类型无效`),
      name: requiredString(artifact, 'name', `流水线产物[${index}]名称无效`),
      size_bytes: requiredNumber(artifact, 'size_bytes', `流水线产物[${index}]大小无效`),
      object_key: requiredString(artifact, 'object_key', `流水线产物[${index}]位置无效`),
    }
  })
  return {
    pipeline_id: requiredString(item, 'pipeline_id', '流水线血缘流水线 ID 无效'),
    project_id: requiredString(item, 'project_id', '流水线血缘项目 ID 无效'),
    pipeline_name: requiredString(item, 'pipeline_name', '流水线血缘名称无效'),
    nodes: item.nodes.map(parseLineageNode), edges, run_states: normalizedStates, artifacts,
  }
}
