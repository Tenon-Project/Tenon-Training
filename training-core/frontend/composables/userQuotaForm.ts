import type {
  GpuPolicyRule,
  RuntimeInstancePolicyRule,
  StoragePolicyRule,
  UserPoolPolicyDetail,
} from './userPoolParsers.ts'
import type { GpuQuotaRow } from './userQuotaParsers.ts'

export interface GpuRuleDraft {
  vendor: string
  model: string
  memoryGb: string
  limit: string
}

export interface RuntimeRuleDraft {
  type: string
  limit: string
}

export interface StorageRuleDraft {
  type: string
  quotaGib: string
}

export interface UserQuotaDraft {
  monthlyUnlimited: boolean
  monthlyLimitInput: string
  gpuCardsLimitInput: string
  runtimeInstancesLimitInput: string
  trainingConcurrencyLimitInput: string
  workspaceConcurrencyLimitInput: string
  cpuCoresLimitInput: string
  cpuModelInput: string
  memoryGbLimitInput: string
  storageGbLimitInput: string
  runnerKindLimitInput: string
  gpuRuleRows: GpuRuleDraft[]
  runtimeRuleRows: RuntimeRuleDraft[]
  storageRuleRows: StorageRuleDraft[]
}

export type QuotaPresetId = 'basic' | 'research' | 'unlimited'
export type QuotaTranslateFn = (key: string, params?: Record<string, string | number>) => string

export const QUOTA_BYTES_PER_GIB = 1024 ** 3

export function formatQuotaDecimal(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toFixed(2).replace(/\.?0+$/, '')
}

function textOrBlank(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return ''
  return String(value)
}

export function createEmptyQuotaDraft(): UserQuotaDraft {
  return {
    monthlyUnlimited: false,
    monthlyLimitInput: '0',
    gpuCardsLimitInput: '',
    runtimeInstancesLimitInput: '',
    trainingConcurrencyLimitInput: '',
    workspaceConcurrencyLimitInput: '',
    cpuCoresLimitInput: '',
    cpuModelInput: '',
    memoryGbLimitInput: '',
    storageGbLimitInput: '',
    runnerKindLimitInput: '',
    gpuRuleRows: [],
    runtimeRuleRows: [],
    storageRuleRows: [],
  }
}

export function hydrateQuotaDraft(detail: UserPoolPolicyDetail | null | undefined): UserQuotaDraft {
  if (!detail) return createEmptyQuotaDraft()
  return {
    monthlyUnlimited: detail.unlimited || detail.total_gpu_hours_per_month === null,
    monthlyLimitInput: detail.total_gpu_hours_per_month === null ? '' : String(detail.total_gpu_hours_per_month),
    gpuCardsLimitInput: textOrBlank(detail.gpu_cards_limit),
    runtimeInstancesLimitInput: textOrBlank(detail.runtime_instances_limit),
    trainingConcurrencyLimitInput: textOrBlank(detail.training_concurrency_limit),
    workspaceConcurrencyLimitInput: textOrBlank(detail.workspace_concurrency_limit),
    cpuCoresLimitInput: textOrBlank(detail.cpu_cores_limit),
    cpuModelInput: detail.cpu_model || '',
    memoryGbLimitInput: textOrBlank(detail.memory_gb_limit),
    storageGbLimitInput: textOrBlank(detail.storage_gb_limit),
    runnerKindLimitInput: detail.runner_kind_limit || '',
    gpuRuleRows: detail.gpu_quotas.map(rule => ({
      vendor: rule.vendor,
      model: rule.model,
      memoryGb: String(rule.memory_gb),
      limit: String(rule.limit),
    })),
    runtimeRuleRows: detail.runtime_instance_quotas.map(rule => ({
      type: rule.type,
      limit: String(rule.limit),
    })),
    storageRuleRows: detail.storage_quotas.map(rule => ({
      type: rule.type,
      quotaGib: formatQuotaDecimal(rule.quota_bytes / QUOTA_BYTES_PER_GIB),
    })),
  }
}

export function buildPresetQuotaDraft(preset: QuotaPresetId): UserQuotaDraft {
  if (preset === 'unlimited') {
    return {
      ...createEmptyQuotaDraft(),
      monthlyUnlimited: true,
      monthlyLimitInput: '',
    }
  }
  if (preset === 'basic') {
    return {
      ...createEmptyQuotaDraft(),
      monthlyUnlimited: false,
      monthlyLimitInput: '100',
      gpuCardsLimitInput: '2',
      runtimeInstancesLimitInput: '2',
      trainingConcurrencyLimitInput: '2',
      workspaceConcurrencyLimitInput: '1',
      cpuCoresLimitInput: '16',
      memoryGbLimitInput: '64',
      storageGbLimitInput: '200',
    }
  }
  return {
    ...createEmptyQuotaDraft(),
    monthlyUnlimited: false,
    monthlyLimitInput: '500',
    gpuCardsLimitInput: '8',
    runtimeInstancesLimitInput: '6',
    trainingConcurrencyLimitInput: '4',
    workspaceConcurrencyLimitInput: '3',
    cpuCoresLimitInput: '64',
    memoryGbLimitInput: '256',
    storageGbLimitInput: '1000',
  }
}

export function mergeInventoryGpuDrafts(rows: GpuRuleDraft[], inventoryGpus: GpuQuotaRow[]): GpuRuleDraft[] {
  const merged = rows.map(row => ({ ...row }))
  const existing = new Set(
    merged.map(item => `${item.vendor.trim().toLowerCase()}\0${item.model.trim().toLowerCase()}\0${item.memoryGb.trim()}`),
  )
  for (const gpu of inventoryGpus) {
    const mem = String(Math.max(0, Math.round(gpu.memory_gb)))
    const key = `${gpu.vendor.trim().toLowerCase()}\0${gpu.model.trim().toLowerCase()}\0${mem}`
    if (!gpu.vendor.trim() || !gpu.model.trim() || existing.has(key)) continue
    existing.add(key)
    merged.push({
      vendor: gpu.vendor.trim(),
      model: gpu.model.trim(),
      memoryGb: mem,
      limit: gpu.quota !== null ? String(gpu.quota) : String(gpu.total ?? 0),
    })
  }
  return merged
}

export function parseOptionalNonNegativeInt(
  raw: string | null | undefined,
  label: string,
  t: QuotaTranslateFn,
): number | null {
  const text = (raw ?? '').trim()
  if (!text) return null
  const num = Number(text)
  if (!Number.isInteger(num) || num < 0) {
    throw new Error(t('training_core.userQuota.edit.errors.nonNegativeInt', { field: label }))
  }
  return num
}

export function parseOptionalNonNegativeDecimal(
  raw: string | null | undefined,
  label: string,
  t: QuotaTranslateFn,
): string | null {
  const text = (raw ?? '').trim()
  if (!text) return null
  const num = Number(text)
  if (!Number.isFinite(num) || num < 0) {
    throw new Error(t('training_core.userQuota.edit.errors.nonNegativeNumber', { field: label }))
  }
  return text
}

export function buildMonthlyPayload(
  draft: UserQuotaDraft,
  t: QuotaTranslateFn,
  committedFloor = 0,
): { total_gpu_hours_per_month: string | null } {
  if (draft.monthlyUnlimited) {
    return { total_gpu_hours_per_month: null }
  }
  const parsedMonthly = parseOptionalNonNegativeDecimal(
    draft.monthlyLimitInput,
    t('training_core.userPools.edit.monthlyQuota'),
    t,
  )
  if (parsedMonthly === null) {
    throw new Error(t('training_core.userPools.messages.invalidQuota'))
  }
  if (committedFloor > 0 && Number(parsedMonthly) < committedFloor - 1e-6) {
    throw new Error(t('training_core.userQuota.edit.errors.committedFloor', { min: formatQuotaDecimal(committedFloor) }))
  }
  return { total_gpu_hours_per_month: parsedMonthly }
}

export function buildConcurrencyPayload(draft: UserQuotaDraft, t: QuotaTranslateFn): Record<string, number | null> {
  return {
    gpu_cards_limit: parseOptionalNonNegativeInt(draft.gpuCardsLimitInput, t('training_core.userQuota.edit.gpuCardsLimit'), t),
    runtime_instances_limit: parseOptionalNonNegativeInt(draft.runtimeInstancesLimitInput, t('training_core.userQuota.edit.runtimeInstancesLimit'), t),
    training_concurrency_limit: parseOptionalNonNegativeInt(draft.trainingConcurrencyLimitInput, t('training_core.userQuota.edit.trainingConcurrencyLimit'), t),
    workspace_concurrency_limit: parseOptionalNonNegativeInt(draft.workspaceConcurrencyLimitInput, t('training_core.userQuota.edit.workspaceConcurrencyLimit'), t),
  }
}

export function buildHardwarePayload(draft: UserQuotaDraft, t: QuotaTranslateFn): Record<string, string | number | null> {
  return {
    cpu_cores_limit: parseOptionalNonNegativeInt(draft.cpuCoresLimitInput, t('training_core.userPools.edit.cpuCoresLimit'), t),
    cpu_model: (draft.cpuModelInput ?? '').trim(),
    memory_gb_limit: parseOptionalNonNegativeDecimal(draft.memoryGbLimitInput, t('training_core.userPools.edit.memoryGbLimit'), t),
    storage_gb_limit: parseOptionalNonNegativeDecimal(draft.storageGbLimitInput, t('training_core.userPools.edit.storageGbLimit'), t),
    runner_kind_limit: draft.runnerKindLimitInput || '',
  }
}

export function buildGranularPayload(draft: UserQuotaDraft, t: QuotaTranslateFn): {
  gpu_quotas: GpuPolicyRule[]
  runtime_instance_quotas: RuntimeInstancePolicyRule[]
  storage_quotas: StoragePolicyRule[]
} {
  const gpuQuotas: GpuPolicyRule[] = []
  const gpuSeen = new Set<string>()
  for (const row of draft.gpuRuleRows) {
    const vendor = row.vendor.trim()
    const model = row.model.trim()
    const memText = row.memoryGb.trim()
    const limitText = row.limit.trim()
    if (!vendor && !model && !memText && !limitText) continue
    const mem = Number(memText)
    const limit = Number(limitText)
    if (!vendor || !model || memText === '' || limitText === '' || !Number.isInteger(mem) || mem < 0 || !Number.isInteger(limit) || limit < 0) {
      throw new Error(t('training_core.userQuota.edit.errors.gpuFieldsRequired'))
    }
    const key = `${vendor.toLowerCase()}\0${model.toLowerCase()}\0${mem}`
    if (gpuSeen.has(key)) throw new Error(t('training_core.userQuota.edit.errors.duplicateGpu'))
    gpuSeen.add(key)
    gpuQuotas.push({ vendor, model, memory_gb: mem, limit })
  }

  const runtimeQuotas: RuntimeInstancePolicyRule[] = []
  const runtimeSeen = new Set<string>()
  for (const row of draft.runtimeRuleRows) {
    const kind = row.type.trim()
    const limitText = row.limit.trim()
    if (!kind && !limitText) continue
    const limit = Number(limitText)
    if (!kind || limitText === '' || !Number.isInteger(limit) || limit < 0) {
      throw new Error(t('training_core.userQuota.edit.errors.runtimeFieldsRequired'))
    }
    const key = kind.toLowerCase()
    if (runtimeSeen.has(key)) throw new Error(t('training_core.userQuota.edit.errors.duplicateRuntime'))
    runtimeSeen.add(key)
    runtimeQuotas.push({ type: kind, limit })
  }

  const storageQuotas: StoragePolicyRule[] = []
  const storageSeen = new Set<string>()
  for (const row of draft.storageRuleRows) {
    const kind = (row.type || '').trim()
    const gibText = row.quotaGib.trim()
    if (!kind && !gibText) continue
    const gib = Number(gibText)
    if (!kind || gibText === '' || !Number.isFinite(gib) || gib < 0) {
      throw new Error(t('training_core.userQuota.edit.errors.storageFieldsRequired'))
    }
    const key = kind.toLowerCase()
    if (storageSeen.has(key)) throw new Error(t('training_core.userQuota.edit.errors.duplicateStorage'))
    storageSeen.add(key)
    storageQuotas.push({ type: kind, quota_bytes: Math.round(gib * QUOTA_BYTES_PER_GIB) })
  }

  return {
    gpu_quotas: gpuQuotas,
    runtime_instance_quotas: runtimeQuotas,
    storage_quotas: storageQuotas,
  }
}
