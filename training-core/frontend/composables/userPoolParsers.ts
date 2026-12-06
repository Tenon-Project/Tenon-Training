export interface GpuPolicyRule {
  vendor: string
  model: string
  memory_gb: number
  limit: number
}

export interface RuntimeInstancePolicyRule {
  type: string
  limit: number
}

export interface StoragePolicyRule {
  type: string
  quota_bytes: number
}

export interface UserPoolItem {
  user_id: string | number
  username: string
  total_gpu_hours_per_month: string | number | null
  used_this_cycle: string | number
  reserved_this_cycle: string | number
  remaining_this_cycle: string | number | null
  cpu_cores_limit: string | number | null
  cpu_model: string
  memory_gb_limit: string | number | null
  storage_gb_limit: string | number | null
  runner_kind_limit: string
  unlimited: boolean
  over_quota?: boolean
  near_exhausted?: boolean
  usage_ratio?: string | number | null
  last_reset_at?: string | null
  gpu_cards_limit?: number | null
  runtime_instances_limit?: number | null
  training_concurrency_limit?: number | null
  workspace_concurrency_limit?: number | null
  gpu_quotas?: GpuPolicyRule[]
  runtime_instance_quotas?: RuntimeInstancePolicyRule[]
  storage_quotas?: StoragePolicyRule[]
}

export interface UserPoolPolicyDetail {
  user_id: number
  username: string
  total_gpu_hours_per_month: string | number | null
  used_this_cycle: string | number
  reserved_this_cycle: string | number
  remaining_this_cycle: string | number | null
  unlimited: boolean
  over_quota: boolean
  near_exhausted: boolean
  last_reset_at: string | null
  cpu_cores_limit: number | null
  cpu_model: string
  memory_gb_limit: string | number | null
  storage_gb_limit: string | number | null
  runner_kind_limit: string
  gpu_cards_limit: number | null
  runtime_instances_limit: number | null
  training_concurrency_limit: number | null
  workspace_concurrency_limit: number | null
  gpu_quotas: GpuPolicyRule[]
  runtime_instance_quotas: RuntimeInstancePolicyRule[]
  storage_quotas: StoragePolicyRule[]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isUserId(value: unknown): value is string | number {
  return (
    (typeof value === 'number' && Number.isInteger(value) && value > 0)
    || (typeof value === 'string' && value.trim().length > 0)
  )
}

function isNumericValue(value: unknown): value is string | number {
  if (typeof value === 'number') return Number.isFinite(value)
  return typeof value === 'string' && value.trim().length > 0 && Number.isFinite(Number(value))
}

function isNullableNumericValue(value: unknown): value is string | number | null {
  return value === null || isNumericValue(value)
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function isNullableInteger(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isInteger(value) && value >= 0)
}

function isGpuRule(value: unknown): value is GpuPolicyRule {
  return isRecord(value)
    && typeof value.vendor === 'string'
    && typeof value.model === 'string'
    && typeof value.memory_gb === 'number' && Number.isInteger(value.memory_gb) && value.memory_gb >= 0
    && typeof value.limit === 'number' && Number.isInteger(value.limit) && value.limit >= 0
}

function isRuntimeRule(value: unknown): value is RuntimeInstancePolicyRule {
  return isRecord(value)
    && typeof value.type === 'string'
    && typeof value.limit === 'number' && Number.isInteger(value.limit) && value.limit >= 0
}

function isStorageRule(value: unknown): value is StoragePolicyRule {
  return isRecord(value)
    && typeof value.type === 'string'
    && typeof value.quota_bytes === 'number' && Number.isInteger(value.quota_bytes) && value.quota_bytes >= 0
}

function isUserPoolItem(value: unknown): value is UserPoolItem {
  if (!isRecord(value)) return false
  return (
    isUserId(value.user_id)
    && typeof value.username === 'string'
    && isNullableNumericValue(value.total_gpu_hours_per_month)
    && isNumericValue(value.used_this_cycle)
    && isNumericValue(value.reserved_this_cycle)
    && isNullableNumericValue(value.remaining_this_cycle)
    && isNullableNumericValue(value.cpu_cores_limit)
    && typeof value.cpu_model === 'string'
    && isNullableNumericValue(value.memory_gb_limit)
    && isNullableNumericValue(value.storage_gb_limit)
    && typeof value.runner_kind_limit === 'string'
    && typeof value.unlimited === 'boolean'
    && (value.over_quota === undefined || typeof value.over_quota === 'boolean')
    && (value.near_exhausted === undefined || typeof value.near_exhausted === 'boolean')
    && (value.last_reset_at === undefined || isNullableString(value.last_reset_at))
    && (value.gpu_cards_limit === undefined || isNullableInteger(value.gpu_cards_limit))
    && (value.runtime_instances_limit === undefined || isNullableInteger(value.runtime_instances_limit))
    && (value.training_concurrency_limit === undefined || isNullableInteger(value.training_concurrency_limit))
    && (value.workspace_concurrency_limit === undefined || isNullableInteger(value.workspace_concurrency_limit))
  )
}

/** 解析 training-core 用户资源池列表；非法响应必须进入页面错误态，不能伪装为空列表。 */
export function parseUserPoolList(value: unknown): UserPoolItem[] {
  if (!isRecord(value) || !Array.isArray(value.list) || !value.list.every(isUserPoolItem)) {
    throw new Error('invalid user pool list response')
  }
  return value.list
}

/** 解析单个用户的资源池完整策略详情。 */
export function parseUserPoolDetail(value: unknown): UserPoolPolicyDetail {
  if (!isRecord(value) || !isUserId(value.user_id)) {
    throw new Error('invalid user pool detail response')
  }
  const userId = typeof value.user_id === 'number' ? value.user_id : Number(value.user_id)
  if (!Number.isInteger(userId) || userId <= 0) {
    throw new Error('invalid user pool detail user_id')
  }
  if (
    !isNullableNumericValue(value.total_gpu_hours_per_month)
    || !isNumericValue(value.used_this_cycle)
    || !isNumericValue(value.reserved_this_cycle)
    || !isNullableNumericValue(value.remaining_this_cycle)
    || typeof value.unlimited !== 'boolean'
  ) {
    throw new Error('invalid user pool detail amounts')
  }
  const gpuQuotas = Array.isArray(value.gpu_quotas) && value.gpu_quotas.every(isGpuRule) ? value.gpu_quotas : []
  const runtimeQuotas = Array.isArray(value.runtime_instance_quotas) && value.runtime_instance_quotas.every(isRuntimeRule)
    ? value.runtime_instance_quotas
    : []
  const storageQuotas = Array.isArray(value.storage_quotas) && value.storage_quotas.every(isStorageRule)
    ? value.storage_quotas
    : []
  return {
    user_id: userId,
    username: typeof value.username === 'string' ? value.username : '',
    total_gpu_hours_per_month: value.total_gpu_hours_per_month,
    used_this_cycle: value.used_this_cycle,
    reserved_this_cycle: value.reserved_this_cycle,
    remaining_this_cycle: value.remaining_this_cycle,
    unlimited: value.unlimited,
    over_quota: Boolean(value.over_quota),
    near_exhausted: Boolean(value.near_exhausted),
    last_reset_at: typeof value.last_reset_at === 'string' ? value.last_reset_at : null,
    cpu_cores_limit: typeof value.cpu_cores_limit === 'number' ? value.cpu_cores_limit : null,
    cpu_model: typeof value.cpu_model === 'string' ? value.cpu_model : '',
    memory_gb_limit: isNullableNumericValue(value.memory_gb_limit) ? value.memory_gb_limit : null,
    storage_gb_limit: isNullableNumericValue(value.storage_gb_limit) ? value.storage_gb_limit : null,
    runner_kind_limit: typeof value.runner_kind_limit === 'string' ? value.runner_kind_limit : '',
    gpu_cards_limit: isNullableInteger(value.gpu_cards_limit) ? value.gpu_cards_limit : null,
    runtime_instances_limit: isNullableInteger(value.runtime_instances_limit) ? value.runtime_instances_limit : null,
    training_concurrency_limit: isNullableInteger(value.training_concurrency_limit) ? value.training_concurrency_limit : null,
    workspace_concurrency_limit: isNullableInteger(value.workspace_concurrency_limit) ? value.workspace_concurrency_limit : null,
    gpu_quotas: gpuQuotas,
    runtime_instance_quotas: runtimeQuotas,
    storage_quotas: storageQuotas,
  }
}
