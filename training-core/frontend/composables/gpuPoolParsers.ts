interface Hardware {
  cpu_model?: string
  cpu_count?: number
  architecture?: string
  memory_bytes?: number
  storage_total_bytes?: number
  storage_free_bytes?: number
  free_cpu_count?: number
  free_memory_bytes?: number
  free_storage_bytes?: number
}
interface ComputeCapacity {
  total_cpu_count?: number
  free_cpu_count?: number
  total_memory_bytes?: number
  free_memory_bytes?: number
  total_storage_bytes?: number
  free_storage_bytes?: number
  cpu_architecture?: string
  has_gpu_members?: boolean
}
const hardwareKeys = ['cpu_count', 'memory_bytes', 'storage_total_bytes', 'storage_free_bytes', 'free_cpu_count', 'free_memory_bytes', 'free_storage_bytes']
const capacityKeys = ['total_cpu_count', 'total_memory_bytes', 'total_storage_bytes', ...hardwareKeys.slice(4)]
function validHardware(row: Record<string, unknown>): boolean {
  return hardwareKeys.every(key => !(key in row) || isNonNegativeInteger(row[key]))
    && ['cpu_model', 'architecture'].every(key => !(key in row) || isString(row[key]))
}
function validCapacity(row: Record<string, unknown>): boolean {
  return capacityKeys.every(key => !(key in row) || isNonNegativeInteger(row[key]))
    && (!('cpu_architecture' in row) || isString(row.cpu_architecture))
    && (!('has_gpu_members' in row) || typeof row.has_gpu_members === 'boolean')
}
export function gibRange(free?: number, total?: number): string {
  return total && free !== undefined ? `${+(free / 2 ** 30).toFixed(1)} / ${+(total / 2 ** 30).toFixed(1)} GiB` : '—'
}

export interface PoolDevice {
  node_uuid: string
  accelerator_id: string
}

export interface ResourcePool extends ComputeCapacity {
  pool_id: string
  slug: string
  name: string
  description: string
  enabled: boolean
  accelerator_backend: string
  vendor: string
  architecture: string
  generation: string
  sdk_family: string
  min_sdk_version: string
  min_compute_capability: string
  sdk_versions: string[]
  compute_capabilities: string[]
  max_gpus_per_node: number
  node_uuids: string[]
  cpu_node_uuids?: string[]
  devices: PoolDevice[]
  total_capacity: number
  idle_capacity: number
  active_allocations: number
}

export interface CapacityItem extends ComputeCapacity {
  slug: string
  name: string
  total_capacity: number
  idle_capacity: number
  active_allocations: number
}

export interface CatalogNode extends Hardware {
  node_id: string
  name: string
  status: string
}

export interface CatalogDevice {
  architecture?: string
  generation?: string
  accelerator_backend?: string
  sdk_family?: string
  node_id: string
  accelerator_id: string
  vendor: string
  model: string
  total_memory_bytes: number
  state: string
}

export interface GpuCatalogResponse {
  nodes: CatalogNode[]
  devices: CatalogDevice[]
}

export interface Allocation {
  id: string
  job_id: string | null
  node_uuid: string
  accelerator_id: string
  vendor: string
  state: string
  reserved_at: string | null
}

export interface GpuInventoryDevice {
  vendor: string
  model: string
  memory_gb: number
  total_count: number
  idle_count: number
}

export interface GpuInventoryNode extends Hardware {
  node_id: string
  name: string
  status: string
  devices: GpuInventoryDevice[]
  total_gpus: number
  idle_gpus: number
  schedulable: boolean
  scheduling_reason: string
  resource_pools: string[]
  last_heartbeat: string | null
}

export interface GpuInventorySummary extends ComputeCapacity {
  node_count: number
  gpu_total: number
  gpu_idle: number
  schedulable_node_count: number
}

export interface GpuInventoryResponse {
  nodes: GpuInventoryNode[]
  summary: GpuInventorySummary
  last_sync_at: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

function isString(value: unknown): value is string {
  return typeof value === 'string'
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0
}

function isNonNegativeNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}

function hasExactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  return Object.keys(value).length === keys.length && keys.every(key => key in value)
}

function isPoolDevice(value: unknown): value is PoolDevice {
  return isRecord(value)
    && isNonEmptyString(value.node_uuid)
    && isNonEmptyString(value.accelerator_id)
}

function isResourcePool(value: unknown): value is Omit<ResourcePool, 'total_capacity' | 'idle_capacity' | 'active_allocations'> & {
  total_capacity?: unknown
  idle_capacity?: unknown
  active_allocations?: unknown
} {
  if (!isRecord(value)) return false
  return (
    isNonEmptyString(value.pool_id)
    && isString(value.slug)
    && isString(value.name)
    && isString(value.description)
    && typeof value.enabled === 'boolean'
    && isString(value.accelerator_backend)
    && isString(value.vendor)
    && isString(value.architecture)
    && isString(value.generation)
    && isString(value.sdk_family)
    && isString(value.min_sdk_version)
    && isString(value.min_compute_capability)
    && Array.isArray(value.sdk_versions)
    && value.sdk_versions.every(isString)
    && Array.isArray(value.compute_capabilities)
    && value.compute_capabilities.every(isString)
    && isNonNegativeInteger(value.max_gpus_per_node)
    && validCapacity(value)
    && (value.cpu_node_uuids === undefined || (Array.isArray(value.cpu_node_uuids) && value.cpu_node_uuids.every(isNonEmptyString)))
    && Array.isArray(value.node_uuids)
    && value.node_uuids.every(isNonEmptyString)
    && Array.isArray(value.devices)
    && value.devices.every(isPoolDevice)
  )
}

function isCapacityItem(value: unknown): value is CapacityItem {
  return isRecord(value)
    && isNonEmptyString(value.slug)
    && isString(value.name)
    && validCapacity(value)
    && isNonNegativeInteger(value.total_capacity)
    && isNonNegativeInteger(value.idle_capacity)
    && isNonNegativeInteger(value.active_allocations)
}

function isCatalogNode(value: unknown): value is CatalogNode {
  return isRecord(value)
    && validHardware(value)
    && isNonEmptyString(value.node_id)
    && isString(value.name)
    && isString(value.status)
}

function isCatalogDevice(value: unknown): value is CatalogDevice {
  return isRecord(value)
    && isNonEmptyString(value.node_id)
    && isNonEmptyString(value.accelerator_id)
    && isString(value.vendor)
    && isString(value.model)
    && isNonNegativeInteger(value.total_memory_bytes)
    && isString(value.state)
}

function isAllocation(value: unknown): value is Allocation {
  return isRecord(value)
    && isNonEmptyString(value.id)
    && (value.job_id === null || isNonEmptyString(value.job_id))
    && isNonEmptyString(value.node_uuid)
    && isNonEmptyString(value.accelerator_id)
    && isString(value.vendor)
    && isNonEmptyString(value.state)
    && (value.reserved_at === null || isString(value.reserved_at))
}

function isGpuInventoryDevice(value: unknown): value is GpuInventoryDevice {
  if (!isRecord(value) || !hasExactKeys(value, ['vendor', 'model', 'memory_gb', 'total_count', 'idle_count'])) return false
  return isString(value.vendor)
    && isString(value.model)
    && isNonNegativeNumber(value.memory_gb)
    && isNonNegativeInteger(value.total_count)
    && isNonNegativeInteger(value.idle_count)
    && value.idle_count <= value.total_count
}

function isGpuInventoryNode(value: unknown): value is GpuInventoryNode {
  if (!isRecord(value) || !hasExactKeys(value, [
    ...[...hardwareKeys, 'cpu_model', 'architecture'].filter(key => key in value),
    'node_id', 'name', 'status', 'devices', 'total_gpus', 'idle_gpus',
    'schedulable', 'scheduling_reason', 'resource_pools', 'last_heartbeat',
  ])) return false
  return validHardware(value) && isNonEmptyString(value.node_id)
    && isString(value.name)
    && isString(value.status)
    && Array.isArray(value.devices)
    && value.devices.every(isGpuInventoryDevice)
    && isNonNegativeInteger(value.total_gpus)
    && isNonNegativeInteger(value.idle_gpus)
    && value.idle_gpus <= value.total_gpus
    && typeof value.schedulable === 'boolean'
    && isNonEmptyString(value.scheduling_reason)
    && Array.isArray(value.resource_pools)
    && value.resource_pools.every(isString)
    && (value.last_heartbeat === null || isString(value.last_heartbeat))
}

function isGpuInventorySummary(value: unknown): value is GpuInventorySummary {
  if (!isRecord(value) || !validCapacity(value) || !hasExactKeys(value, [...capacityKeys.filter(key => key in value), 'node_count', 'gpu_total', 'gpu_idle', 'schedulable_node_count'])) return false
  return isNonNegativeInteger(value.node_count)
    && isNonNegativeInteger(value.gpu_total)
    && isNonNegativeInteger(value.gpu_idle)
    && isNonNegativeInteger(value.schedulable_node_count)
    && value.schedulable_node_count <= value.node_count
    && value.gpu_idle <= value.gpu_total
}

function parseList<T>(value: unknown, guard: (item: unknown) => item is T, label: string): T[] {
  if (!isRecord(value) || !Array.isArray(value.list) || !value.list.every(guard)) {
    throw new Error(`invalid ${label} response`)
  }
  return value.list
}

export function parseResourcePoolList(value: unknown): ResourcePool[] {
  return parseList(value, isResourcePool, 'GPU resource pool list').map(pool => ({
    ...pool,
    total_capacity: 0,
    idle_capacity: 0,
    active_allocations: 0,
  }))
}

export function parseResourcePoolCapacity(value: unknown): CapacityItem[] {
  return parseList(value, isCapacityItem, 'GPU resource pool capacity')
}

export function parseGpuCatalog(value: unknown): GpuCatalogResponse {
  if (!isRecord(value) || !Array.isArray(value.nodes) || !value.nodes.every(isCatalogNode)
    || !Array.isArray(value.devices) || !value.devices.every(isCatalogDevice)) {
    throw new Error('invalid GPU catalog response')
  }
  return { nodes: value.nodes, devices: value.devices }
}

export function parseResourcePoolAllocations(value: unknown): Allocation[] {
  return parseList(value, isAllocation, 'GPU allocation list')
}

export function parseGpuInventory(value: unknown): GpuInventoryResponse {
  if (!isRecord(value)
    || !hasExactKeys(value, ['nodes', 'summary', 'last_sync_at'])
    || !Array.isArray(value.nodes)
    || !value.nodes.every(isGpuInventoryNode)
    || !isGpuInventorySummary(value.summary)
    || !isNonEmptyString(value.last_sync_at)) {
    throw new Error('invalid GPU inventory response')
  }
  if (new Set(value.nodes.map(node => node.node_id)).size !== value.nodes.length
    || value.nodes.some(node => node.devices.reduce((sum, device) => sum + device.total_count, 0) !== node.total_gpus
      || node.devices.reduce((sum, device) => sum + device.idle_count, 0) !== node.idle_gpus)
    || value.summary.node_count !== value.nodes.length
    || value.summary.gpu_total !== value.nodes.reduce((sum, node) => sum + node.total_gpus, 0)
    || value.summary.gpu_idle !== value.nodes.reduce((sum, node) => sum + node.idle_gpus, 0)
    || value.summary.schedulable_node_count !== value.nodes.filter(node => node.schedulable).length) {
    throw new Error('inconsistent GPU inventory response')
  }
  return {
    nodes: value.nodes,
    summary: value.summary,
    last_sync_at: value.last_sync_at,
  }
}
