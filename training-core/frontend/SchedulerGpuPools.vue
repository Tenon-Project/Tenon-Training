<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onMounted, ref, watch } from 'vue'
import { schedulerEndpoints } from './composables/schedulerEndpoints.ts'
import { useSchedulerApi } from './composables/useSchedulerApi.ts'
import { useSchedulerI18n } from './composables/useSchedulerI18n.ts'
import { useSchedulerPresentation } from './composables/useSchedulerPresentation.ts'
import GpuInventoryNodeDetail, { type NodeDeviceTargetState } from './components/GpuInventoryNodeDetail.vue'
import { useGpuInventoryPresentation } from './composables/useGpuInventoryPresentation.ts'
import {
  gibRange,
  parseGpuCatalog,
  parseGpuInventory,
  parseResourcePoolAllocations,
  parseResourcePoolCapacity,
  parseResourcePoolList,
  type Allocation,
  type CapacityItem,
  type CatalogDevice,
  type CatalogNode,
  type GpuInventoryNode,
  type GpuInventoryResponse,
  type PoolDevice,
  type ResourcePool,
} from './composables/gpuPoolParsers.ts'

type DeviceState = NodeDeviceTargetState
type StatusFilter = 'all' | 'online' | 'offline' | 'unknown'
type SchedulabilityFilter = 'all' | 'schedulable' | 'unschedulable'
type QuickSegment = 'all' | 'withGpu' | 'schedulable' | 'offline'

interface DeviceOption extends CatalogDevice {
  key: string
  title: string
  disabled?: boolean
}

interface NodeOption {
  title: string
  value: string
  disabled?: boolean
}

interface PoolForm {
  slug: string
  name: string
  description: string
  enabled: boolean
  cpuMembers: string[]
  nodeMembers: string[]
  deviceMembers: DeviceOption[]
}

interface SummaryCard {
  key: string
  label: string
  value: number
  hint: string
  icon: string
  tone: 'primary' | 'success' | 'info' | 'warning'
}

const { apiCall, confirm, hasPermission, loading, notify } = useSchedulerApi()
const { t } = useSchedulerI18n()
useSchedulerPresentation()
const { statusLabel, statusColor, schedulingReasonLabel, formatMemory, formatHeartbeat } = useGpuInventoryPresentation()

const inventory = ref<GpuInventoryResponse | null>(null)
const pools = ref<ResourcePool[]>([])
const capacity = ref<CapacityItem[]>([])
const catalogNodes = ref<CatalogNode[]>([])
const catalogDevices = ref<CatalogDevice[]>([])
const loadingPage = ref(false)
const loadError = ref('')
const managementError = ref('')
const search = ref<string | null>('')
const statusFilter = ref<StatusFilter>('all')
const vendorFilter = ref('')
const modelFilter = ref('')
const schedulabilityFilter = ref<SchedulabilityFilter>('all')
const resourcePoolFilter = ref('')
const gpuOnlyFilter = ref(false)
const filtersExpanded = ref(false)
const selectedNodeIds = ref<string[]>([])
const selectedNode = ref<GpuInventoryNode | null>(null)
const nodeDrawerOpen = ref(false)
const maintenanceDialogOpen = ref(false)
const savingPool = ref(false)
const togglingPoolSlug = ref('')
const savingState = ref(false)
const batchBusy = ref(false)
const deletingPoolSlug = ref('')
const loadingAllocations = ref(false)
const editorOpen = ref(false)
const editorMode = ref<'create' | 'edit'>('create')
const batchPoolDialogOpen = ref(false)
const batchPoolAction = ref<'add' | 'remove'>('add')
const batchTargetPoolSlug = ref('')
const allocationOpen = ref(false)
const allocationPool = ref<ResourcePool | null>(null)
const allocations = ref<Allocation[]>([])
const allocationError = ref('')
const copiedJobId = ref('')
const form = ref<PoolForm>({ slug: '', name: '', description: '', enabled: true, cpuMembers: [], nodeMembers: [], deviceMembers: [] })
const deviceState = ref<{ node_uuid: string; accelerator_id: string; state: DeviceState }>({ node_uuid: '', accelerator_id: '', state: 'drain' })

const canManage = computed(() => hasPermission('plugin.training-core.training.scheduler.admin'))
const busy = computed(() => loading.value > 0 || loadingPage.value)
const nodes = computed(() => inventory.value?.nodes ?? [])
const lastSyncAt = computed(() => inventory.value?.last_sync_at ?? '')
const hasActiveFilters = computed(() => (
  Boolean((search.value ?? '').trim())
  || statusFilter.value !== 'all'
  || Boolean(vendorFilter.value)
  || Boolean(modelFilter.value)
  || schedulabilityFilter.value !== 'all'
  || Boolean(resourcePoolFilter.value)
  || gpuOnlyFilter.value
))

const activeQuickSegment = computed<QuickSegment>(() => {
  if (gpuOnlyFilter.value && statusFilter.value === 'all' && schedulabilityFilter.value === 'all') return 'withGpu'
  if (schedulabilityFilter.value === 'schedulable' && !gpuOnlyFilter.value && statusFilter.value === 'all') return 'schedulable'
  if (statusFilter.value === 'offline' && !gpuOnlyFilter.value && schedulabilityFilter.value === 'all') return 'offline'
  if (!gpuOnlyFilter.value && statusFilter.value === 'all' && schedulabilityFilter.value === 'all') return 'all'
  return 'all'
})

const vendorOptions = computed(() => [
  { title: t('training_scheduler.gpuPools.inventory.filters.allVendors', '全部厂商'), value: '' },
  ...Array.from(new Set(nodes.value.flatMap(node => node.devices.map(device => device.vendor.trim()).filter(Boolean)))).sort((left, right) => left.localeCompare(right)).map(value => ({ title: value, value })),
])
const modelOptions = computed(() => [
  { title: t('training_scheduler.gpuPools.inventory.filters.allModels', '全部型号'), value: '' },
  ...Array.from(new Set(nodes.value.flatMap(node => node.devices.map(device => device.model.trim()).filter(Boolean)))).sort((left, right) => left.localeCompare(right)).map(value => ({ title: value, value })),
])
const resourcePoolOptions = computed(() => [
  { title: t('training_scheduler.gpuPools.inventory.filters.allResourcePools', '全部资源池'), value: '' },
  ...Array.from(new Set([
    ...nodes.value.flatMap(node => node.resource_pools.map(pool => pool.trim()).filter(Boolean)),
    ...pools.value.map(pool => (pool.name || pool.slug).trim()).filter(Boolean),
  ])).sort((left, right) => left.localeCompare(right)).map(value => ({ title: value, value })),
])
const schedulabilityOptions = computed(() => [
  { title: t('training_scheduler.gpuPools.inventory.filters.allSchedulability', '全部调度状态'), value: 'all' },
  { title: t('training_scheduler.gpuPools.inventory.filters.schedulable', '可调度'), value: 'schedulable' },
  { title: t('training_scheduler.gpuPools.inventory.filters.unschedulable', '不可调度'), value: 'unschedulable' },
])
const filteredNodes = computed(() => {
  const keyword = (search.value ?? '').trim().toLocaleLowerCase()
  return nodes.value.filter(node => {
    const matchesStatus = statusFilter.value === 'all' || node.status === statusFilter.value
    const matchesGpu = !gpuOnlyFilter.value || hasGpuDevices(node)
    const matchesVendor = !vendorFilter.value || node.devices.some(device => device.vendor.trim() === vendorFilter.value)
    const matchesModel = !modelFilter.value || node.devices.some(device => device.model.trim() === modelFilter.value)
    const matchesSchedulability = schedulabilityFilter.value === 'all' || (schedulabilityFilter.value === 'schedulable' ? node.schedulable : !node.schedulable)
    const matchesRuntimePool = !resourcePoolFilter.value || node.resource_pools.includes(resourcePoolFilter.value)
    const searchable = [node.name, node.status, ...node.devices.flatMap(device => [device.vendor, device.model]), ...node.resource_pools].join(' ').toLocaleLowerCase()
    return matchesStatus && matchesGpu && matchesVendor && matchesModel && matchesSchedulability && matchesRuntimePool && (!keyword || searchable.includes(keyword))
  })
})
const summaryCards = computed<SummaryCard[]>(() => {
  const summary = inventory.value?.summary
  const onlineCount = nodes.value.filter(node => node.status === 'online').length
  const totalGpus = summary?.gpu_total ?? 0
  const idleGpus = summary?.gpu_idle ?? 0
  const idlePercent = totalGpus > 0 ? Math.round((idleGpus / totalGpus) * 100) : 0
  return [
    {
      key: 'nodes',
      label: t('training_scheduler.gpuPools.inventory.summary.nodes', '节点'),
      value: summary?.node_count ?? 0,
      hint: inventory.value ? t('training_scheduler.gpuPools.labels.onlineNodes', '在线 {count}', { count: onlineCount }) : '',
      icon: 'mdi-server-outline',
      tone: 'primary',
    },
    {
      key: 'gpus',
      label: t('training_scheduler.gpuPools.inventory.summary.gpus', 'GPU 总数'),
      value: totalGpus,
      hint: pools.value.length ? t('training_scheduler.gpuPools.poolCount', '{count} 个资源池', { count: pools.value.length }) : '',
      icon: 'mdi-memory',
      tone: 'info',
    },
    {
      key: 'idle',
      label: t('training_scheduler.gpuPools.inventory.summary.idle', '空闲 GPU'),
      value: idleGpus,
      hint: totalGpus > 0 ? t('training_scheduler.gpuPools.labels.availabilityRate', '可用率 {percent}%', { percent: idlePercent }) : '',
      icon: 'mdi-checkbox-marked-circle-outline',
      tone: 'success',
    },
    {
      key: 'schedulable',
      label: t('training_scheduler.gpuPools.inventory.summary.schedulable', '可调度节点'),
      value: summary?.schedulable_node_count ?? 0,
      hint: '',
      icon: 'mdi-play-circle-outline',
      tone: 'warning',
    },
  ]
})
const statusOptions = computed(() => [
  { title: t('training_scheduler.gpuPools.inventory.filters.allStatuses', '全部状态'), value: 'all' },
  { title: t('training_scheduler.gpuPools.nodeStates.online', '在线'), value: 'online' },
  { title: t('training_scheduler.gpuPools.nodeStates.offline', '离线'), value: 'offline' },
  { title: t('training_scheduler.gpuPools.nodeStates.unknown', '状态未知'), value: 'unknown' },
])
const headers = computed(() => [
  { title: t('training_scheduler.gpuPools.inventory.headers.node', '节点'), key: 'node', sortable: false },
  { title: 'CPU', key: 'cpu', sortable: false },
  { title: t('training_core.poolMemory', '内存'), key: 'memory', sortable: false },
  { title: t('training_core.poolStorage', '存储'), key: 'storage', sortable: false },
  { title: t('training_scheduler.gpuPools.inventory.headers.spec', 'GPU 规格'), key: 'spec', sortable: false },
  { title: t('training_scheduler.gpuPools.inventory.headers.capacity', '空闲 / 总数'), key: 'capacity', sortable: false },
  { title: t('training_scheduler.gpuPools.inventory.headers.schedulability', '调度状态'), key: 'schedulability', sortable: false },
  { title: t('training_scheduler.gpuPools.inventory.headers.resourcePool', '资源池'), key: 'resource_pools', sortable: false },
  { title: t('training_scheduler.gpuPools.inventory.headers.heartbeat', '最新心跳'), key: 'last_heartbeat', sortable: false },
  { title: '', key: 'actions', sortable: false, align: 'end' as const },
])
const allocationHeaders = computed(() => [
  { title: t('training_scheduler.gpuPools.allocationHeaders.job', '训练任务'), key: 'job_id' },
  { title: t('training_scheduler.gpuPools.allocationHeaders.node', '节点'), key: 'node_uuid' },
  { title: t('training_scheduler.gpuPools.allocationHeaders.device', 'GPU'), key: 'accelerator_id' },
  { title: t('training_scheduler.gpuPools.allocationHeaders.vendor', '厂商'), key: 'vendor' },
  { title: t('training_scheduler.gpuPools.allocationHeaders.state', '状态'), key: 'state' },
  { title: t('training_scheduler.gpuPools.allocationHeaders.reservedAt', '保留时间'), key: 'reserved_at' },
])
const stateOptions = computed(() => [
  { title: t('training_scheduler.gpuPools.deviceStates.drain', '暂停调度'), value: 'drain' },
  { title: t('training_scheduler.gpuPools.deviceStates.online', '在线'), value: 'online' },
  { title: t('training_scheduler.gpuPools.deviceStates.offline', '离线'), value: 'offline' },
])
const selectableNodeOptions = computed<NodeOption[]>(() => catalogNodes.value.map(node => ({ title: nodeLabelFromNode(node), value: node.node_id })).sort((left, right) => left.title.localeCompare(right.title)))
const nodeOptions = computed<NodeOption[]>(() => {
  const options = [...selectableNodeOptions.value]
  const knownIds = new Set(options.map(option => canonicalNodeId(option.value)))
  for (const nodeId of pools.value.flatMap(pool => [...pool.node_uuids, ...(pool.cpu_node_uuids || []), ...pool.devices.map(device => device.node_uuid)])) {
    const canonical = canonicalNodeId(nodeId)
    if (knownIds.has(canonical)) continue
    knownIds.add(canonical)
    options.push({ title: t('training_scheduler.gpuPools.labels.unavailableNode', '不可用节点'), value: nodeId, disabled: true })
  }
  return options.sort((left, right) => left.title.localeCompare(right.title))
})
const deviceOptions = computed<DeviceOption[]>(() => {
  const options: DeviceOption[] = catalogDevices.value.map(device => ({ ...device, key: deviceKey(device.node_id, device.accelerator_id), title: deviceTitle(device) }))
  const knownKeys = new Set(options.map(option => option.key))
  for (const device of pools.value.flatMap(pool => pool.devices)) {
    const key = deviceKey(device.node_uuid, device.accelerator_id)
    if (knownKeys.has(key)) continue
    knownKeys.add(key)
    options.push({ node_id: device.node_uuid, accelerator_id: device.accelerator_id, vendor: '', model: '', total_memory_bytes: 0, state: '', key, title: t('training_scheduler.gpuPools.labels.unavailableGpu', '不可用 GPU'), disabled: true })
  }
  return options.sort((left, right) => left.title.localeCompare(right.title))
})
const selectedNodeDeviceOptions = computed<DeviceOption[]>(() => deviceOptions.value.filter(option => !option.disabled && option.node_id === deviceState.value.node_uuid))
const selectedNodes = computed<GpuInventoryNode[]>(() => {
  const idSet = new Set(selectedNodeIds.value)
  return nodes.value.filter(node => idSet.has(node.node_id))
})
const selectedGpuNodeIds = computed<string[]>(() => selectedNodes.value.filter(hasGpuDevices).map(node => node.node_id))
const selectedPoolNodeIds = computed(() => {
  const selected = new Set(selectedNodeIds.value)
  return selectableNodeOptions.value.filter(node => selected.has(node.value)).map(node => node.value)
})
const poolTargetOptions = computed(() => pools.value.map(pool => ({ title: `${pool.name || pool.slug} (${pool.slug})`, value: pool.slug })))
const otherPoolsForEditor = computed(() => {
  const editingSlug = editorMode.value === 'edit' ? form.value.slug : ''
  return pools.value.filter(pool => pool.slug !== editingSlug)
})
const occupiedNodePools = computed(() => {
  const map = new Map<string, string[]>()
  const addOwner = (nodeId: string, poolLabel: string): void => {
    const key = canonicalNodeId(nodeId)
    const existing = map.get(key)
    if (!existing) {
      map.set(key, [poolLabel])
    } else if (!existing.includes(poolLabel)) {
      existing.push(poolLabel)
    }
  }
  for (const pool of otherPoolsForEditor.value) {
    const label = poolDisplayName(pool)
    for (const nodeId of pool.node_uuids) addOwner(nodeId, label)
    for (const device of pool.devices) addOwner(device.node_uuid, label)
  }
  return map
})
const archByNode = computed(() => {
  const aliases: Record<string, string> = { amd64: 'x86_64', x64: 'x86_64', aarch64: 'arm64', loong64: 'loongarch64' }
  return new Map(catalogNodes.value.map(node => {
    const arch = node.architecture?.trim().toLowerCase() || ''
    return [canonicalNodeId(node.node_id), aliases[arch] || arch] as const
  }))
})
const cardsByNode = computed(() => {
  const result = new Map<string, CatalogDevice[]>()
  for (const card of catalogDevices.value) {
    const key = canonicalNodeId(card.node_id)
    const cards = result.get(key) || []
    cards.push(card)
    result.set(key, cards)
  }
  return result
})
function cpuArch(id: string): string {
  return archByNode.value.get(canonicalNodeId(id)) || ''
}
function nodeCards(id: string) {
  return cardsByNode.value.get(canonicalNodeId(id)) || []
}
function incompatible(id: string, cards: CatalogDevice[]) {
  const { nodeMembers, cpuMembers, deviceMembers } = form.value
  const ids = [...nodeMembers, ...cpuMembers, ...deviceMembers.map(card => card.node_id), id]
  if (new Set(ids.map(cpuArch)).size > 1) return true
  const all = [...nodeMembers.flatMap(nodeCards), ...deviceMembers, ...cards]
  const keys = ['accelerator_backend', 'vendor', 'architecture', 'generation', 'sdk_family'] as const
  return keys.some(key => new Set(all.map(card => card[key]?.trim().toLowerCase()).filter(Boolean)).size > 1)
}
function conflict<T extends NodeOption | DeviceOption>(item: T) {
  return { ...item, disabled: true, title: item.title + ' · ' + t('training_core.poolConflict', '架构不兼容') }
}
const cpuOptions = computed(() => nodeOptions.value.map(item => {
  const occupied = otherPoolsForEditor.value.some(pool => pool.cpu_node_uuids?.some(id => canonicalNodeId(id) === canonicalNodeId(item.value)))
  if (occupied) return { ...item, disabled: true, title: item.title + ' · ' + t('training_core.poolTaken', '已分配') }
  return incompatible(item.value, []) ? conflict(item) : item
}))
function cpuNodeMemberItemProps(item: NodeOption) {
  return { disabled: Boolean(item.disabled) && !form.value.cpuMembers.some(id => canonicalNodeId(id) === canonicalNodeId(item.value)) }
}
function setCpuNodes(ids: string[]) {
  form.value.cpuMembers = normalizeNodeMembers(ids)
  const chosen = new Set(ids.map(canonicalNodeId))
  form.value.nodeMembers = form.value.nodeMembers.filter(id => !chosen.has(canonicalNodeId(id)))
  form.value.deviceMembers = form.value.deviceMembers.filter(card => !chosen.has(canonicalNodeId(card.node_id)))
}
const editorNodeOptions = computed<NodeOption[]>(() => nodeOptions.value.map(option => {
  if (option.disabled || !nodeCards(option.value).length) return { ...option, disabled: true }
  if (incompatible(option.value, nodeCards(option.value))) return conflict(option)
  const assignedPools = occupiedNodePools.value.get(canonicalNodeId(option.value))
  if (!assignedPools?.length) return option
  return {
    ...option,
    disabled: true,
    title: `${option.title} · ${t('training_scheduler.gpuPools.editor.assignedToPool', '已分配至 {pools}', { pools: assignedPools.join('、') })}`,
  }
}))
const hasSelectableOnlineGpuNodes = computed(() => {
  const gpuNodeSet = new Set(catalogDevices.value.map(device => canonicalNodeId(device.node_id)))
  return catalogNodes.value.some(
    node => node.status === 'online'
      && gpuNodeSet.has(canonicalNodeId(node.node_id))
      && !occupiedNodePools.value.has(canonicalNodeId(node.node_id)),
  )
})
const availableDevices = computed(() => {
  const whole = new Set(form.value.nodeMembers.map(canonicalNodeId))
  const selectedKeys = new Set(form.value.deviceMembers.map(device => device.key))
  return deviceOptions.value
    .filter(device => (!device.disabled || selectedKeys.has(device.key)) && !whole.has(canonicalNodeId(device.node_id)))
    .map(device => {
      if (device.disabled) return device
      if (incompatible(device.node_id, [device])) return conflict(device)
      const assignedPools = deviceAssignedPools(device.node_id, device.accelerator_id, otherPoolsForEditor.value)
      if (!assignedPools.length) return device
      return {
        ...device,
        disabled: true,
        title: `${device.title} · ${t('training_scheduler.gpuPools.editor.assignedToPool', '已分配至 {pools}', { pools: assignedPools.join('、') })}`,
      }
    })
})
const catalogGpuModels = computed(() => {
  const counts = new Map<string, number>()
  const selected = new Set(form.value.deviceMembers.map(device => device.key))
  for (const device of availableDevices.value) {
    if (device.disabled || selected.has(device.key)) continue
    const model = gpuModel(device)
    counts.set(model, (counts.get(model) ?? 0) + 1)
  }
  return Array.from(counts.entries())
    .map(([model, count]) => ({ model, count }))
    .sort((left, right) => right.count - left.count || left.model.localeCompare(right.model))
})

watch(() => deviceState.value.node_uuid, () => {
  if (!selectedNodeDeviceOptions.value.some(option => option.accelerator_id === deviceState.value.accelerator_id)) deviceState.value.accelerator_id = ''
})
watch(inventory, value => {
  if (!selectedNode.value || !value) return
  selectedNode.value = value.nodes.find(node => node.node_id === selectedNode.value?.node_id) ?? null
  if (!selectedNode.value) nodeDrawerOpen.value = false
})

function canonicalNodeId(value: string): string { return value.trim().replace(/-/g, '').toLowerCase() }
function deviceKey(nodeId: string, acceleratorId: string): string { return `${canonicalNodeId(nodeId)}\u0000${acceleratorId.trim()}` }
function poolDisplayName(pool: ResourcePool): string { return (pool.name || pool.slug).trim() || pool.slug }
function deviceAssignedPools(nodeId: string, acceleratorId: string, targetPools: ResourcePool[]): string[] {
  const canonical = canonicalNodeId(nodeId)
  const acc = acceleratorId.trim()
  const owners: string[] = []
  for (const pool of targetPools) {
    const ownedByNode = pool.node_uuids.some(id => canonicalNodeId(id) === canonical)
    const ownedByDevice = pool.devices.some(
      device => canonicalNodeId(device.node_uuid) === canonical && device.accelerator_id.trim() === acc,
    )
    if (!ownedByNode && !ownedByDevice) continue
    const label = poolDisplayName(pool)
    if (!owners.includes(label)) owners.push(label)
  }
  return owners
}
function isNodeOccupiedByPools(nodeId: string, targetPools: ResourcePool[]): boolean {
  const canonical = canonicalNodeId(nodeId)
  return targetPools.some(
    pool => pool.node_uuids.some(id => canonicalNodeId(id) === canonical)
      || pool.devices.some(device => canonicalNodeId(device.node_uuid) === canonical),
  )
}
function nodeMemberItemProps(item: NodeOption): { disabled: boolean } {
  const selected = form.value.nodeMembers.some(id => canonicalNodeId(id) === canonicalNodeId(item.value))
  return { disabled: Boolean(item.disabled) && !selected }
}
function deviceMemberItemProps(item: DeviceOption): { disabled: boolean } {
  const selected = form.value.deviceMembers.some(device => device.key === item.key)
  return { disabled: Boolean(item.disabled) && !selected }
}
function nodeLabelFromNode(node: CatalogNode): string {
  const name = node.name.trim() || t('training_scheduler.gpuPools.labels.unnamedNode', '未命名节点')
  return `${name} · ${statusLabel(node.status)}`
}
function nodeLabel(nodeId: string): string {
  const catalogMatch = selectableNodeOptions.value.find(option => option.value === nodeId)?.title
  if (catalogMatch) return catalogMatch
  const inventoryMatch = nodes.value.find(node => node.node_id === nodeId)?.name
  if (inventoryMatch) return inventoryMatch
  return nodeOptions.value.find(option => option.value === nodeId)?.title || t('training_scheduler.gpuPools.labels.unavailableNode', '不可用节点')
}
function gpuModel(device: CatalogDevice): string { return device.model.trim() || device.vendor.trim() || t('training_scheduler.gpuPools.labels.unknownGpu', '未知 GPU') }
function formatCatalogMemory(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return t('training_scheduler.gpuPools.labels.memoryUnknown', '显存未知')
  return formatMemory(bytes / 1024 ** 3)
}
function gpuStateLabel(state: string): string {
  if (state === 'online') return t('training_scheduler.gpuPools.deviceStates.online', '在线')
  if (state === 'offline') return t('training_scheduler.gpuPools.deviceStates.offline', '离线')
  if (state === 'drain') return t('training_scheduler.gpuPools.deviceStates.drain', '暂停调度')
  return t('training_scheduler.gpuPools.deviceStates.unknown', '状态未知')
}
function gpuStateColor(state: string): string {
  if (state === 'online') return 'success'
  if (state === 'drain') return 'warning'
  if (state === 'offline') return 'error'
  return 'default'
}
function deviceTitle(device: CatalogDevice): string { return `${nodeLabel(device.node_id)} · ${device.accelerator_id} · ${gpuModel(device)} · ${formatCatalogMemory(device.total_memory_bytes)} · ${gpuStateLabel(device.state)}` }
function poolDeviceOption(device: PoolDevice): DeviceOption {
  const key = deviceKey(device.node_uuid, device.accelerator_id)
  return deviceOptions.value.find(option => option.key === key) || {
    node_id: device.node_uuid, accelerator_id: device.accelerator_id, vendor: '', model: '', total_memory_bytes: 0, state: '', key, title: t('training_scheduler.gpuPools.labels.unavailableGpu', '不可用 GPU'), disabled: true,
  }
}
function inventoryLabels(pool: ResourcePool): string[] {
  const includedNodeIds = new Set(pool.node_uuids.map(canonicalNodeId))
  const explicitDevices = new Set(pool.devices.map(device => deviceKey(device.node_uuid, device.accelerator_id)))
  return Array.from(new Set(catalogDevices.value.filter(device => includedNodeIds.has(canonicalNodeId(device.node_id)) || explicitDevices.has(deviceKey(device.node_id, device.accelerator_id))).map(device => `${gpuModel(device)} · ${formatCatalogMemory(device.total_memory_bytes)}`)))
}
function poolIdlePercent(pool: ResourcePool): number {
  if (!pool.total_capacity || pool.total_capacity <= 0) return 0
  return Math.min(100, Math.max(0, Math.round((pool.idle_capacity / pool.total_capacity) * 100)))
}
function poolFilterValue(pool: ResourcePool): string {
  return (pool.name || pool.slug).trim()
}
function isPoolFilterActive(pool: ResourcePool): boolean {
  const value = poolFilterValue(pool)
  return Boolean(value) && resourcePoolFilter.value === value
}
function togglePoolFilter(pool: ResourcePool): void {
  const value = poolFilterValue(pool)
  if (!value) return
  resourcePoolFilter.value = resourcePoolFilter.value === value ? '' : value
}
function applyPoolNameFilter(poolName: string): void {
  resourcePoolFilter.value = resourcePoolFilter.value === poolName ? '' : poolName
}
function applyQuickSegment(segment: QuickSegment): void {
  if (segment === 'all') {
    gpuOnlyFilter.value = false
    statusFilter.value = 'all'
    schedulabilityFilter.value = 'all'
    return
  }
  if (segment === 'withGpu') {
    gpuOnlyFilter.value = true
    statusFilter.value = 'all'
    schedulabilityFilter.value = 'all'
    return
  }
  if (segment === 'schedulable') {
    gpuOnlyFilter.value = false
    statusFilter.value = 'all'
    schedulabilityFilter.value = 'schedulable'
    return
  }
  gpuOnlyFilter.value = false
  statusFilter.value = 'offline'
  schedulabilityFilter.value = 'all'
}
function allocationJobLabel(allocation: Allocation): string {
  return allocation.job_id ? t('training_scheduler.gpuPools.labels.allocatedJob', '训练任务') : t('training_scheduler.gpuPools.labels.systemReservation', '系统预留')
}
async function copyAllocationJobId(jobId: string): Promise<void> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(jobId)
      copiedJobId.value = jobId
      setTimeout(() => { if (copiedJobId.value === jobId) copiedJobId.value = '' }, 1600)
    } catch {
      /* 忽略剪贴板权限拒绝，避免阻断表格交互。 */
    }
  }
}
function requireSchedulerAdmin(): boolean {
  if (canManage.value) return true
  notify(t('training_scheduler.gpuPools.messages.adminRequired', '需要调度管理员权限'), 'warning')
  return false
}
function clearFilters(): void {
  search.value = ''
  statusFilter.value = 'all'
  vendorFilter.value = ''
  modelFilter.value = ''
  schedulabilityFilter.value = 'all'
  resourcePoolFilter.value = ''
  gpuOnlyFilter.value = false
}
function hasGpuDevices(node: GpuInventoryNode): boolean { return node.devices.length > 0 && node.total_gpus > 0 }
function displayVendor(node: GpuInventoryNode): string {
  const vendors = Array.from(new Set(node.devices.map(device => device.vendor.trim()).filter(Boolean)))
  return vendors.join(' / ') || '—'
}
function displayModels(node: GpuInventoryNode): string {
  if (!node.devices.length) return t('training_scheduler.gpuPools.inventory.labels.noGpuShort', '无 GPU')
  const models = Array.from(new Set(node.devices.map(device => device.model.trim()).filter(Boolean)))
  return models.join(' / ') || '—'
}
function displayMemories(node: GpuInventoryNode): string {
  if (!node.devices.length) return '—'
  const memories = Array.from(new Set(node.devices.filter(device => Number.isFinite(device.memory_gb) && device.memory_gb > 0).map(device => formatMemory(device.memory_gb))))
  return memories.join(' / ') || '—'
}
function displaySpecSummary(node: GpuInventoryNode): string {
  if (!hasGpuDevices(node)) return t('training_scheduler.gpuPools.inventory.labels.noGpuShort', '无 GPU')
  const parts = node.devices.map(device => {
    const label = [device.vendor.trim(), device.model.trim()].filter(Boolean).join(' ') || t('training_scheduler.gpuPools.labels.unknownGpu', '未知 GPU')
    const mem = Number.isFinite(device.memory_gb) && device.memory_gb > 0 ? formatMemory(device.memory_gb) : ''
    return mem ? `${label} · ${mem}` : label
  })
  return Array.from(new Set(parts)).join(' / ')
}
function nodeIdlePercent(node: GpuInventoryNode): number {
  if (!node.total_gpus || node.total_gpus <= 0) return 0
  return Math.min(100, Math.max(0, Math.round((node.idle_gpus / node.total_gpus) * 100)))
}
function displayHeartbeat(value: string | null): string {
  if (!value || !Number.isFinite(Date.parse(value))) return '—'
  return formatHeartbeat(value)
}
function openNodeRow(_event: Event, payload: { item: GpuInventoryNode }): void { openNode(payload.item) }

async function loadManagementData(): Promise<void> {
  managementError.value = ''
  try {
    const [poolResponse, capacityResponse, catalogResponse] = await Promise.all([
      apiCall<unknown>(client => client.get(schedulerEndpoints.gpuPools.list(true)), true),
      apiCall<unknown>(client => client.get(schedulerEndpoints.gpuPools.capacity()), true),
      apiCall<unknown>(client => client.get(schedulerEndpoints.gpuPools.catalog()), true),
    ])
    if (!poolResponse || !capacityResponse || !catalogResponse) throw new Error('management data unavailable')
    capacity.value = parseResourcePoolCapacity(capacityResponse)
    const catalog = parseGpuCatalog(catalogResponse)
    catalogNodes.value = catalog.nodes
    catalogDevices.value = catalog.devices
    const capacityBySlug = new Map(capacity.value.map(item => [item.slug, item]))
    pools.value = parseResourcePoolList(poolResponse).map(pool => ({ ...pool, ...(capacityBySlug.get(pool.slug) || {}) }))
  } catch {
    managementError.value = t('training_scheduler.gpuPools.messages.managementLoadFailed', '资源池维护数据暂时不可用。')
  }
}
async function load(): Promise<void> {
  if (loadingPage.value) return
  loadingPage.value = true
  loadError.value = ''
  try {
    const response = await apiCall<unknown>(client => client.get(schedulerEndpoints.gpuInventory()), true)
    if (!response) throw new Error('inventory unavailable')
    inventory.value = parseGpuInventory(response)
    const validIds = new Set(inventory.value.nodes.map(node => node.node_id))
    selectedNodeIds.value = selectedNodeIds.value.filter(nodeId => validIds.has(nodeId))
  } catch {
    inventory.value = null
    selectedNodeIds.value = []
    loadError.value = t('training_scheduler.gpuPools.messages.loadFailed', '无法加载 节点库存，请稍后重试。')
  } finally {
    loadingPage.value = false
  }
  void loadManagementData()
}
function openNode(node: GpuInventoryNode): void { selectedNode.value = node; nodeDrawerOpen.value = true }
function openMaintenance(node?: GpuInventoryNode): void {
  if (!requireSchedulerAdmin()) return
  if (node) {
    deviceState.value.node_uuid = node.node_id
    deviceState.value.accelerator_id = ''
  } else if (!deviceState.value.node_uuid && selectableNodeOptions.value.length) {
    deviceState.value.node_uuid = selectableNodeOptions.value[0].value
  }
  maintenanceDialogOpen.value = true
  if (!pools.value.length && !managementError.value) void loadManagementData()
}
function uniqueSlug(base: string): string {
  const existing = new Set(pools.value.map(pool => pool.slug))
  let candidate = base
  for (let index = 2; existing.has(candidate); index++) {
    const suffix = `-${index}`
    candidate = base.slice(0, 64 - suffix.length) + suffix
  }
  return candidate
}
const customSlug = ref(false)
const poolSlug = computed({
  get() {
    if (customSlug.value || form.value.slug || !form.value.name.trim()) return form.value.slug
    const base = form.value.name.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').slice(0, 64).replace(/^-+|-+$/g, '')
    return uniqueSlug(base || 'gpu-pool')
  },
  set(value: string) {
    customSlug.value = true
    form.value.slug = value.trim()
  },
})
const slugError = computed(() => {
  if (editorMode.value === 'edit' || (!customSlug.value && !poolSlug.value)) return ''
  if (!/^[a-zA-Z0-9_-]{1,64}$/.test(poolSlug.value)) return t('training_scheduler.gpuPools.editor.slugHint', '仅支持字母、数字、下划线和短横线')
  return pools.value.some(pool => pool.slug === poolSlug.value)
    ? t('training_scheduler.gpuPools.editor.duplicate', '该标识已被使用，请换一个')
    : ''
})
const canSavePool = computed(() => Boolean(form.value.name.trim() && poolSlug.value && !slugError.value &&
  (form.value.cpuMembers.length || form.value.nodeMembers.length || form.value.deviceMembers.length)))
function openCreate(initialNodeIds: string[] | Event = []): void {
  if (!requireSchedulerAdmin()) return
  if (managementError.value) {
    notify(managementError.value, 'warning')
    return
  }
  editorMode.value = 'create'
  customSlug.value = false
  const validNodeSet = new Set(nodeOptions.value.filter(option => !option.disabled).map(option => canonicalNodeId(option.value)))
  const presetNodes = Array.isArray(initialNodeIds)
    ? normalizeNodeMembers(initialNodeIds).filter(
      nodeId => validNodeSet.has(canonicalNodeId(nodeId)) && !isNodeOccupiedByPools(nodeId, pools.value),
    )
    : []
  form.value = { slug: '', name: '', description: '', enabled: true, cpuMembers: [], nodeMembers: [], deviceMembers: [] }
  for (const id of presetNodes) {
    const cards = nodeCards(id)
    if (incompatible(id, cards)) continue
    if (cards.length) form.value.nodeMembers.push(id)
    else if (!cpuOptions.value.find(option => option.value === id)?.disabled) form.value.cpuMembers.push(id)
  }
  editorOpen.value = true
}
function openEdit(pool: ResourcePool): void {
  if (!requireSchedulerAdmin()) return
  editorMode.value = 'edit'
  const catalogByCanonical = new Map(selectableNodeOptions.value.map(option => [canonicalNodeId(option.value), option.value]))
  const resolvedNodeMembers = normalizeNodeMembers(
    pool.node_uuids.map(nodeId => catalogByCanonical.get(canonicalNodeId(nodeId)) ?? nodeId),
  )
  form.value = { slug: pool.slug, name: pool.name, description: pool.description || '', enabled: pool.enabled, cpuMembers: [...(pool.cpu_node_uuids || [])], nodeMembers: resolvedNodeMembers, deviceMembers: pool.devices.map(poolDeviceOption) }
  editorOpen.value = true
}
function clonePool(pool: ResourcePool): void {
  if (!requireSchedulerAdmin()) return
  editorMode.value = 'create'
  customSlug.value = true
  const suffix = t('training_scheduler.gpuPools.actions.clone', '克隆')
  form.value = {
    slug: uniqueSlug(`${pool.slug.slice(0, 59)}-copy`),
    name: `${pool.name || pool.slug} (${suffix})`,
    description: pool.description || '',
    enabled: pool.enabled,
    cpuMembers: [], nodeMembers: [],
    deviceMembers: [],
  }
  editorOpen.value = true
}
function selectAllOnlineNodes(): void {
  const gpuNodeSet = new Set(catalogDevices.value.map(device => canonicalNodeId(device.node_id)))
  const onlineIds = catalogNodes.value
    .filter(
      node => node.status === 'online'
        && gpuNodeSet.has(canonicalNodeId(node.node_id))
        && !occupiedNodePools.value.has(canonicalNodeId(node.node_id)),
    )
    .map(node => node.node_id)
  for (const id of onlineIds) {
    if (!incompatible(id, nodeCards(id))) setWholeNodes([...form.value.nodeMembers, id])
  }
}
function setWholeNodes(ids: string[]): void {
  const currentSet = new Set(form.value.nodeMembers.map(canonicalNodeId))
  form.value.nodeMembers = normalizeNodeMembers(ids).filter(
    nodeId => currentSet.has(canonicalNodeId(nodeId)) || !occupiedNodePools.value.has(canonicalNodeId(nodeId)),
  )
  const whole = new Set(form.value.nodeMembers.map(canonicalNodeId))
  form.value.cpuMembers = form.value.cpuMembers.filter(id => !whole.has(canonicalNodeId(id)))
  form.value.deviceMembers = form.value.deviceMembers.filter(device => !whole.has(canonicalNodeId(device.node_id)))
}
function setDeviceMembers(devices: DeviceOption[]): void {
  form.value.cpuMembers = form.value.cpuMembers.filter(id => !devices.some(card => canonicalNodeId(card.node_id) === canonicalNodeId(id)))
  const currentKeys = new Set(form.value.deviceMembers.map(device => device.key))
  form.value.deviceMembers = devices.filter(
    device => currentKeys.has(device.key) || !device.disabled,
  )
}
function addDevicesByModel(model: string): void {
  const selected = new Map(form.value.deviceMembers.map(device => [device.key, device]))
  for (const device of availableDevices.value) {
    if (!device.disabled && gpuModel(device) === model && !incompatible(device.node_id, [...selected.values(), device])) selected.set(device.key, device)
  }
  setDeviceMembers([...selected.values()])
}
function clearNodeSelection(): void {
  selectedNodeIds.value = []
}
function createPoolFromSelection(): void {
  if (!requireSchedulerAdmin()) return
  if (managementError.value) {
    notify(managementError.value, 'warning')
    return
  }
  if (!selectedPoolNodeIds.value.length) {
    notify(t('training_scheduler.gpuPools.batch.noGpuSelected', '所选节点均无 GPU，无法变更 GPU 状态'), 'warning')
    return
  }
  const eligible = selectedPoolNodeIds.value.filter(id => !isNodeOccupiedByPools(id, pools.value))
  const skipped = selectedPoolNodeIds.value.length - eligible.length
  if (!eligible.length) {
    notify(t('training_scheduler.gpuPools.batch.alreadyAssigned', '所选节点已有 GPU 分配至其他资源池，不能重复加入'), 'warning')
    return
  }
  if (skipped > 0) {
    notify(t('training_scheduler.gpuPools.batch.skippedAssigned', '已自动跳过 {count} 台已分配至其他资源池的节点', { count: skipped }), 'warning')
  }
  openCreate(eligible)
}
function openBatchPoolDialog(action: 'add' | 'remove'): void {
  if (!requireSchedulerAdmin()) return
  if (managementError.value) {
    notify(managementError.value, 'warning')
    return
  }
  if (action === 'add' && !selectedPoolNodeIds.value.length) {
    notify(t('training_scheduler.gpuPools.batch.noGpuSelected', '所选节点均无 GPU，无法变更 GPU 状态'), 'warning')
    return
  }
  if (!pools.value.length) {
    if (action === 'add') createPoolFromSelection()
    return
  }
  batchPoolAction.value = action
  batchTargetPoolSlug.value = pools.value[0]?.slug || ''
  batchPoolDialogOpen.value = true
}
async function quickTogglePoolEnabled(pool: ResourcePool, nextEnabled: boolean): Promise<void> {
  if (togglingPoolSlug.value || !requireSchedulerAdmin()) return
  if (nextEnabled === pool.enabled) return
  togglingPoolSlug.value = pool.slug
  try {
    const saved = await apiCall(client => client.post(schedulerEndpoints.gpuPools.upsert(), {
      slug: pool.slug,
      name: pool.name,
      description: pool.description || '',
      enabled: nextEnabled,
      cpu_node_uuids: pool.cpu_node_uuids,
      node_uuids: pool.node_uuids,
      devices: pool.devices.map(device => ({ node_uuid: device.node_uuid, accelerator_id: device.accelerator_id })),
    }))
    if (!saved) return
    notify(t('training_scheduler.gpuPools.messages.saved', '资源池已保存'), 'success')
    await load()
  } finally {
    togglingPoolSlug.value = ''
  }
}
async function applyBatchPoolMembership(): Promise<void> {
  if (batchBusy.value || !requireSchedulerAdmin()) return
  const pool = pools.value.find(item => item.slug === batchTargetPoolSlug.value)
  if (!pool) return
  let nextCpuNodes = pool.cpu_node_uuids || []
  let nextNodeUuids: string[] = []
  let nextDevices: Array<{ node_uuid: string; accelerator_id: string }> = []
  let changedCount = 0
  let skippedOccupiedCount = 0
  if (batchPoolAction.value === 'add') {
    const otherPools = pools.value.filter(item => item.slug !== pool.slug)
    const existingSet = new Set([...pool.node_uuids, ...nextCpuNodes].map(canonicalNodeId))
    const cpuOnly = (id: string) => pool.has_gpu_members === false || !nodeCards(id).length
    const occupiedIds = selectedPoolNodeIds.value.filter(id => cpuOnly(id)
      ? otherPools.some(other => other.cpu_node_uuids?.some(node => canonicalNodeId(node) === canonicalNodeId(id)))
      : isNodeOccupiedByPools(id, otherPools))
    skippedOccupiedCount = occupiedIds.length
    const eligibleAdditions = selectedPoolNodeIds.value.filter(
      id => !existingSet.has(canonicalNodeId(id)) && !occupiedIds.includes(id),
    )
    if (!eligibleAdditions.length) {
      if (skippedOccupiedCount > 0) {
        notify(t('training_scheduler.gpuPools.batch.alreadyAssigned', '所选节点已有 GPU 分配至其他资源池，不能重复加入'), 'warning')
      }
      batchPoolDialogOpen.value = false
      return
    }
    changedCount = eligibleAdditions.length
    nextCpuNodes = normalizeNodeMembers([...nextCpuNodes, ...eligibleAdditions.filter(cpuOnly)])
    nextNodeUuids = normalizeNodeMembers([...pool.node_uuids, ...eligibleAdditions.filter(id => !cpuOnly(id))])
    const wholeSet = new Set(nextNodeUuids.map(canonicalNodeId))
    nextCpuNodes = nextCpuNodes.filter(id => !wholeSet.has(canonicalNodeId(id)))
    nextDevices = pool.devices
      .filter(device => !wholeSet.has(canonicalNodeId(device.node_uuid)))
      .map(device => ({ node_uuid: device.node_uuid, accelerator_id: device.accelerator_id }))
  } else {
    const removeSet = new Set(selectedNodeIds.value.map(canonicalNodeId))
    nextCpuNodes = nextCpuNodes.filter(id => !removeSet.has(canonicalNodeId(id)))
    nextNodeUuids = pool.node_uuids.filter(id => !removeSet.has(canonicalNodeId(id)))
    nextDevices = pool.devices
      .filter(device => !removeSet.has(canonicalNodeId(device.node_uuid)))
      .map(device => ({ node_uuid: device.node_uuid, accelerator_id: device.accelerator_id }))
    changedCount = selectedNodeIds.value.filter(
      id => {
        const canonical = canonicalNodeId(id)
        return [...pool.node_uuids, ...(pool.cpu_node_uuids || [])].some(nodeId => canonicalNodeId(nodeId) === canonical)
          || pool.devices.some(device => canonicalNodeId(device.node_uuid) === canonical)
      },
    ).length
    if (!nextCpuNodes.length && !nextNodeUuids.length && !nextDevices.length) {
      notify(t('training_scheduler.gpuPools.messages.memberRequired', '请至少选择一个节点或一张显卡'), 'warning')
      return
    }
  }
  batchBusy.value = true
  try {
    const saved = await apiCall(client => client.post(schedulerEndpoints.gpuPools.upsert(), {
      slug: pool.slug,
      name: pool.name,
      description: pool.description || '',
      enabled: pool.enabled,
      cpu_node_uuids: nextCpuNodes,
      node_uuids: nextNodeUuids,
      devices: nextDevices,
    }))
    if (!saved) return
    batchPoolDialogOpen.value = false
    selectedNodeIds.value = []
    notify(
      batchPoolAction.value === 'add'
        ? (skippedOccupiedCount > 0
          ? t('training_scheduler.gpuPools.batch.addedToPoolWithSkipped', '已将 {count} 台节点加入资源池“{pool}”，已跳过 {skipped} 台已分配节点', { count: changedCount, pool: pool.name || pool.slug, skipped: skippedOccupiedCount })
          : t('training_scheduler.gpuPools.batch.addedToPool', '已将 {count} 台节点加入资源池“{pool}”', { count: changedCount, pool: pool.name || pool.slug }))
        : t('training_scheduler.gpuPools.batch.removedFromPool', '已从资源池“{pool}”移出 {count} 台节点', { count: changedCount, pool: pool.name || pool.slug }),
      skippedOccupiedCount > 0 ? 'warning' : 'success',
    )
    await load()
  } finally {
    batchBusy.value = false
  }
}
async function applyBatchDeviceState(targetState: DeviceState): Promise<void> {
  if (batchBusy.value || !requireSchedulerAdmin()) return
  const targets = selectedGpuNodeIds.value
  if (!targets.length) {
    notify(t('training_scheduler.gpuPools.batch.noGpuSelected', '所选节点均无 GPU，无法变更 GPU 状态'), 'warning')
    return
  }
  if (targetState === 'drain' || targetState === 'offline') {
    const approved = await confirm(
      t('training_scheduler.gpuPools.confirm.deviceStateTitle', '确认设备维护状态'),
      t('training_scheduler.gpuPools.batch.stateConfirm', '将所选 {count} 台 GPU 节点设为“{state}”？这会立即影响其调度状态。', { count: targets.length, state: gpuStateLabel(targetState) }),
      'warning',
    )
    if (!approved) return
  }
  batchBusy.value = true
  try {
    let succeeded = 0
    let failed = 0
    let affectedGpus = 0
    const failedIds: string[] = []
    const workerLimit = Math.min(4, targets.length)
    let cursor = 0
    const runWorker = async (): Promise<void> => {
      while (cursor < targets.length) {
        const nodeId = targets[cursor]
        cursor += 1
        const response = await apiCall<{ affected?: number }>(
          client => client.post(schedulerEndpoints.gpuPools.setDeviceState(), { node_uuid: nodeId, state: targetState }),
          true,
        )
        if (response) {
          succeeded += 1
          affectedGpus += response.affected ?? 0
        } else {
          failed += 1
          failedIds.push(nodeId)
        }
      }
    }
    await Promise.all(Array.from({ length: workerLimit }, () => runWorker()))
    if (failed === 0) {
      selectedNodeIds.value = []
      notify(t('training_scheduler.gpuPools.batch.stateCompleted', '批量更新完成：成功 {succeeded} 台，共影响 {gpus} 张 GPU', { succeeded, gpus: affectedGpus }), 'success')
    } else {
      selectedNodeIds.value = failedIds
      notify(t('training_scheduler.gpuPools.batch.statePartial', '批量更新完成：成功 {succeeded} 台，失败 {failed} 台', { succeeded, failed }), succeeded > 0 ? 'warning' : 'error')
    }
    await load()
  } finally {
    batchBusy.value = false
  }
}
function normalizeNodeMembers(values: string[]): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const raw of values) {
    const trimmed = raw.trim()
    if (!trimmed) continue
    const canonical = canonicalNodeId(trimmed)
    if (seen.has(canonical)) continue
    seen.add(canonical)
    result.push(trimmed)
  }
  return result
}
async function savePool(): Promise<void> {
  if (savingPool.value || !requireSchedulerAdmin()) return
  if (!canSavePool.value) return
  const slug = poolSlug.value
  const name = form.value.name.trim()
  const nodeUuids = normalizeNodeMembers(form.value.nodeMembers)
  const devices = form.value.deviceMembers.map(device => ({ node_uuid: device.node_id, accelerator_id: device.accelerator_id }))
  if (!slug || !name) { notify(t('training_scheduler.gpuPools.messages.nameAndSlugRequired', '请填写资源池名称和标识'), 'warning'); return }
  if (!form.value.cpuMembers.length && !nodeUuids.length && !devices.length) { notify(t('training_scheduler.gpuPools.messages.memberRequired', '请至少选择一个节点或一张显卡'), 'warning'); return }
  savingPool.value = true
  try {
    const saved = await apiCall(client => client.post(schedulerEndpoints.gpuPools.upsert(), { slug, name, description: form.value.description.trim(), enabled: form.value.enabled, node_uuids: nodeUuids, cpu_node_uuids: form.value.cpuMembers, devices }))
    if (!saved) return
    editorOpen.value = false
    notify(t('training_scheduler.gpuPools.messages.saved', '资源池已保存'), 'success')
    await load()
  } finally { savingPool.value = false }
}
async function removePool(pool: ResourcePool): Promise<void> {
  if (deletingPoolSlug.value || !requireSchedulerAdmin()) return
  const approved = await confirm(t('training_scheduler.common.confirm', '确认操作'), t('training_scheduler.gpuPools.confirm.delete', '删除资源池“{name}”？', { name: pool.name || t('training_scheduler.gpuPools.labels.unknownPool', '未命名资源池') }), 'error')
  if (!approved) return
  deletingPoolSlug.value = pool.slug
  try {
    const deleted = await apiCall(client => client.post(schedulerEndpoints.gpuPools.delete(pool.slug), {}))
    if (!deleted) return
    if (isPoolFilterActive(pool)) resourcePoolFilter.value = ''
    notify(t('training_scheduler.gpuPools.messages.deleted', '资源池已删除'), 'success')
    await load()
  } finally { deletingPoolSlug.value = '' }
}
async function showAllocations(pool: ResourcePool): Promise<void> {
  allocationPool.value = pool; allocationOpen.value = true; loadingAllocations.value = true; allocationError.value = ''
  try {
    const response = await apiCall<unknown>(client => client.get(schedulerEndpoints.gpuPools.allocations(pool.slug)), true)
    if (!response) throw new Error('allocation unavailable')
    allocations.value = parseResourcePoolAllocations(response)
  } catch { allocations.value = []; allocationError.value = t('training_scheduler.gpuPools.messages.allocationsLoadFailed', '无法加载活跃分配，请重试。') }
  finally { loadingAllocations.value = false }
}
async function submitDeviceState(nodeUuidRaw: string, acceleratorIdRaw: string | undefined, targetState: DeviceState): Promise<boolean> {
  if (savingState.value || !requireSchedulerAdmin()) return false
  const nodeUuid = nodeUuidRaw.trim()
  if (!nodeUuid || !selectableNodeOptions.value.some(option => option.value === nodeUuid)) {
    notify(t('training_scheduler.gpuPools.messages.nodeRequired', '请选择节点'), 'warning')
    return false
  }
  const acceleratorId = (acceleratorIdRaw || '').trim()
  const selectedDevice = deviceOptions.value.find(option => !option.disabled && option.node_id === nodeUuid && option.accelerator_id === acceleratorId)
  const target = selectedDevice?.title || nodeLabel(nodeUuid)
  savingState.value = true
  try {
    if (targetState === 'drain' || targetState === 'offline') {
      const approved = await confirm(
        t('training_scheduler.gpuPools.confirm.deviceStateTitle', '确认设备维护状态'),
        t('training_scheduler.gpuPools.confirm.deviceState', '将 {target} 设为“{state}”？这会立即影响其调度状态。', { target, state: gpuStateLabel(targetState) }),
        'warning',
      )
      if (!approved) return false
    }
    const response = await apiCall<{ affected?: number }>(client => client.post(schedulerEndpoints.gpuPools.setDeviceState(), {
      node_uuid: nodeUuid,
      accelerator_id: acceleratorId || undefined,
      state: targetState,
    }))
    if (!response) return false
    notify(t('training_scheduler.gpuPools.messages.stateUpdated', '状态已更新，影响 {count} 张 GPU', { count: response.affected ?? 0 }), 'success')
    await load()
    return true
  } finally {
    savingState.value = false
  }
}
async function applyDeviceState(): Promise<void> {
  const updated = await submitDeviceState(deviceState.value.node_uuid, deviceState.value.accelerator_id || undefined, deviceState.value.state)
  if (updated) maintenanceDialogOpen.value = false
}
async function handleDrawerDeviceState(payload: { nodeUuid: string; acceleratorId?: string; state: DeviceState }): Promise<void> {
  await submitDeviceState(payload.nodeUuid, payload.acceleratorId, payload.state)
}
onMounted(() => { void load() })
</script>

<template>
  <v-container fluid class="scheduler-gpu-pools pa-0">
    <header class="scheduler-gpu-pools__header">
      <div class="scheduler-gpu-pools__header-copy">
        <h1 class="scheduler-gpu-pools__title">{{ t('training_scheduler.gpuPools.title', '资源池') }}</h1>
        <span v-if="lastSyncAt" class="scheduler-gpu-pools__sync">
          <v-icon icon="mdi-clock-outline" size="14" aria-hidden="true" />
          {{ t('training_scheduler.gpuPools.inventory.lastSync', '最近同步：{time}', { time: formatHeartbeat(lastSyncAt) }) }}
        </span>
      </div>
      <div class="scheduler-gpu-pools__header-actions">
        <v-btn rounded="lg" size="small" variant="tonal" prepend-icon="mdi-refresh" :loading="busy" :disabled="busy" @click="load">{{ t('training_scheduler.common.refresh', '刷新') }}</v-btn>
        <v-btn v-if="canManage" rounded="lg" size="small" variant="outlined" prepend-icon="mdi-wrench-outline" :disabled="busy" @click="openMaintenance()">{{ t('training_scheduler.gpuPools.deviceState.action', '设备维护') }}</v-btn>
        <v-btn v-if="canManage" rounded="lg" size="small" color="primary" variant="flat" prepend-icon="mdi-plus" :disabled="busy || Boolean(managementError)" @click="openCreate">{{ t('training_scheduler.gpuPools.actions.create', '新建资源池') }}</v-btn>
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" density="comfortable" class="scheduler-gpu-pools__alert">
      <div class="d-flex flex-wrap align-center justify-space-between ga-3">
        <span>{{ loadError }}</span>
        <v-btn variant="text" size="small" rounded="lg" :disabled="busy" @click="load">{{ t('training_scheduler.gpuPools.messages.retry', '重试') }}</v-btn>
      </div>
    </v-alert>

    <template v-if="!loadError">
      <section class="scheduler-gpu-pools__summary" :aria-label="t('training_scheduler.gpuPools.inventory.summary.aria', 'GPU 库存概览')">
        <div v-for="card in summaryCards" :key="card.key" class="scheduler-gpu-pools__summary-card" :class="`scheduler-gpu-pools__summary-card--${card.tone}`">
          <div class="scheduler-gpu-pools__summary-icon" :class="`scheduler-gpu-pools__summary-icon--${card.tone}`">
            <v-icon :icon="card.icon" size="20" aria-hidden="true" />
          </div>
          <div class="scheduler-gpu-pools__summary-copy">
            <div class="scheduler-gpu-pools__summary-label">{{ card.label }}</div>
            <div class="scheduler-gpu-pools__summary-value-row">
              <div v-if="inventory" class="text-h5 scheduler-gpu-pools__summary-value">{{ card.value }}</div>
              <v-progress-circular v-else indeterminate size="18" width="2" color="primary" :aria-label="t('training_scheduler.gpuPools.inventory.loading', '正在读取 节点库存…')" />
              <span v-if="inventory && card.hint" class="scheduler-gpu-pools__summary-hint">{{ card.hint }}</span>
            </div>
          </div>
        </div>
      </section>

      <v-card variant="outlined" class="scheduler-gpu-pools__pools-card">
        <div class="scheduler-gpu-pools__section-header">
          <div class="d-flex align-center flex-wrap ga-2 min-w-0">
            <h2 class="scheduler-gpu-pools__section-title">{{ t('training_scheduler.gpuPools.sectionTitle', '资源池列表') }}</h2>
            <v-chip size="x-small" variant="tonal" color="primary">{{ t('training_scheduler.gpuPools.poolCount', '{count} 个资源池', { count: pools.length }) }}</v-chip>
            <v-chip v-if="resourcePoolFilter" size="x-small" variant="tonal" color="info" closable @click:close="resourcePoolFilter = ''">{{ resourcePoolFilter }}</v-chip>
          </div>
          <div v-if="canManage && pools.length" class="d-flex align-center ga-2">
            <v-btn rounded="lg" size="x-small" variant="tonal" color="primary" prepend-icon="mdi-plus" :disabled="Boolean(managementError)" @click="openCreate">{{ t('training_scheduler.gpuPools.actions.create', '新建资源池') }}</v-btn>
          </div>
        </div>

        <v-alert v-if="managementError" type="warning" variant="tonal" density="compact" class="ma-4">
          <div class="d-flex flex-wrap align-center justify-space-between ga-3">
            <span>{{ managementError }}</span>
            <v-btn variant="text" size="small" rounded="lg" @click="loadManagementData">{{ t('training_scheduler.gpuPools.messages.retry', '重试') }}</v-btn>
          </div>
        </v-alert>

        <div v-else-if="!pools.length && !loadingPage" class="scheduler-gpu-pools__pools-empty">
          <div class="scheduler-gpu-pools__pools-empty-copy">
            <StateIllustration name="no-resource-pools" :width="88" />
            <div>
              <div class="font-weight-medium text-body-2">{{ t('training_scheduler.gpuPools.empty', '尚未配置资源池') }}</div>
              <div class="text-caption text-medium-emphasis">{{ t('training_scheduler.gpuPools.emptyDescription', '可按整机、仅 CPU 算力或指定 GPU 划分资源池。') }}</div>
            </div>
          </div>
          <v-btn v-if="canManage" rounded="lg" size="small" color="primary" variant="tonal" prepend-icon="mdi-plus" @click="openCreate">{{ t('training_scheduler.gpuPools.actions.create', '新建资源池') }}</v-btn>
        </div>

        <div v-else-if="pools.length" class="scheduler-gpu-pools__pools-grid">
          <article
            v-for="pool in pools"
            :key="pool.slug"
            class="scheduler-gpu-pools__pool-item"
            :class="{ 'scheduler-gpu-pools__pool-item--selected': isPoolFilterActive(pool) }"
          >
            <div class="scheduler-gpu-pools__pool-top">
              <div class="min-w-0">
                <div class="scheduler-gpu-pools__pool-name" :title="pool.name">{{ pool.name || t('training_scheduler.gpuPools.labels.unknownPool', '未命名资源池') }}</div>
                <div class="scheduler-gpu-pools__pool-slug">{{ pool.slug }}</div>
              </div>
              <div class="d-flex align-center ga-2 flex-shrink-0">
                <v-chip size="x-small" :color="pool.enabled ? 'success' : 'default'" variant="tonal">{{ pool.enabled ? t('training_scheduler.gpuPools.status.enabled', '启用') : t('training_scheduler.gpuPools.status.disabled', '停用') }}</v-chip>
                <v-switch
                  v-if="canManage"
                  :model-value="pool.enabled"
                  class="scheduler-gpu-pools__pool-switch"
                  color="primary"
                  density="compact"
                  hide-details
                  inset
                  :loading="togglingPoolSlug === pool.slug"
                  :disabled="Boolean(togglingPoolSlug) || batchBusy"
                  :aria-label="t('training_scheduler.gpuPools.editor.enabled', '启用调度')"
                  @update:model-value="value => quickTogglePoolEnabled(pool, Boolean(value))"
                />
              </div>
            </div>

            <div class="scheduler-gpu-pools__pool-capacity">
              <div class="d-flex flex-wrap ga-1">
                <v-chip v-if="pool.has_gpu_members === false" size="small">{{ t('training_core.poolPure', '纯 CPU') }}</v-chip>
                <v-chip v-if="pool.cpu_architecture" size="small">{{ pool.cpu_architecture }}</v-chip>
                <v-chip v-if="pool.architecture" size="small">{{ pool.architecture }}</v-chip>
              </div>
              <div v-if="pool.total_cpu_count" class="text-body-2">{{ pool.free_cpu_count }} / {{ pool.total_cpu_count }} vCPU</div>
              <div class="text-caption">{{ t('training_core.poolMemory', '内存') }} {{ gibRange(pool.free_memory_bytes, pool.total_memory_bytes) }}</div>
              <div class="text-caption">{{ t('training_core.poolStorage', '存储') }} {{ gibRange(pool.free_storage_bytes, pool.total_storage_bytes) }}</div>
              <div v-if="pool.has_gpu_members !== false" class="scheduler-gpu-pools__pool-capacity-row">
                <span class="text-caption text-medium-emphasis">{{ t('training_scheduler.gpuPools.headers.capacity', '空闲 / 总数') }}</span>
                <span class="scheduler-gpu-pools__pool-capacity-num">
                  <strong :class="pool.idle_capacity > 0 ? 'text-success' : 'text-medium-emphasis'">{{ pool.idle_capacity }}</strong>
                  <span class="text-medium-emphasis"> / {{ pool.total_capacity }}</span>
                  <span class="scheduler-gpu-pools__pool-alloc-sep">·</span>
                  <span class="text-caption text-medium-emphasis">{{ t('training_scheduler.gpuPools.summary.activeAllocations', '活跃分配 {count}', { count: pool.active_allocations }) }}</span>
                </span>
              </div>
              <v-progress-linear v-if="pool.has_gpu_members !== false" :model-value="poolIdlePercent(pool)" :color="pool.enabled ? 'primary' : 'default'" height="5" rounded />
            </div>

            <div class="scheduler-gpu-pools__members">
              <v-chip v-if="pool.cpu_node_uuids?.length" size="x-small" variant="outlined">{{ t('training_core.poolCpu', '仅 CPU 算力') }} · {{ pool.cpu_node_uuids.length }}</v-chip>
              <v-chip v-if="pool.node_uuids.length" size="x-small" variant="outlined">{{ t('training_scheduler.gpuPools.labels.nodeMemberCount', '{count} 台整机', { count: pool.node_uuids.length }) }}</v-chip>
              <v-chip v-if="pool.devices.length" size="x-small" variant="outlined">{{ t('training_scheduler.gpuPools.labels.deviceMemberCount', '{count} 张 GPU', { count: pool.devices.length }) }}</v-chip>
              <v-chip v-for="label in inventoryLabels(pool)" :key="label" size="x-small" color="info" variant="tonal">{{ label }}</v-chip>
              <span v-if="!pool.cpu_node_uuids?.length && !inventoryLabels(pool).length && !pool.node_uuids.length && !pool.devices.length" class="text-caption text-medium-emphasis">{{ t('training_scheduler.gpuPools.labels.noMembers', '暂无成员') }}</span>
            </div>

            <div class="scheduler-gpu-pools__pool-actions">
              <v-btn size="x-small" rounded="lg" :variant="isPoolFilterActive(pool) ? 'flat' : 'tonal'" :color="isPoolFilterActive(pool) ? 'primary' : 'default'" prepend-icon="mdi-filter-outline" @click="togglePoolFilter(pool)">
                {{ isPoolFilterActive(pool) ? t('training_scheduler.gpuPools.actions.clearPoolFilter', '取消筛选') : t('training_scheduler.gpuPools.actions.filterPool', '筛选节点') }}
              </v-btn>
              <v-btn size="x-small" rounded="lg" variant="text" color="primary" @click="showAllocations(pool)">{{ t('training_scheduler.gpuPools.actions.allocations', '查看分配') }}</v-btn>
              <v-spacer />
              <v-btn v-if="canManage" size="x-small" rounded="lg" variant="text" icon="mdi-content-copy" :title="t('training_scheduler.gpuPools.actions.clone', '克隆')" :aria-label="t('training_scheduler.gpuPools.actions.clone', '克隆')" @click="clonePool(pool)" />
              <v-btn v-if="canManage" size="x-small" rounded="lg" variant="text" icon="mdi-pencil-outline" :title="t('training_scheduler.gpuPools.actions.edit', '编辑')" :aria-label="t('training_scheduler.gpuPools.actions.edit', '编辑')" @click="openEdit(pool)" />
              <v-btn v-if="canManage" size="x-small" rounded="lg" variant="text" color="error" icon="mdi-delete-outline" :loading="deletingPoolSlug === pool.slug" :disabled="Boolean(deletingPoolSlug)" :title="t('training_scheduler.gpuPools.actions.delete', '删除')" :aria-label="t('training_scheduler.gpuPools.actions.delete', '删除')" @click="removePool(pool)" />
            </div>
          </article>
        </div>
      </v-card>

      <v-card variant="outlined" class="scheduler-gpu-pools__inventory-card">
        <div class="scheduler-gpu-pools__inventory-title">
          <div class="d-flex align-center flex-wrap ga-2 min-w-0">
            <h2 class="scheduler-gpu-pools__section-title">{{ t('training_scheduler.gpuPools.inventory.title', '节点库存') }}</h2>
            <v-chip size="x-small" variant="tonal" color="primary">
              {{ hasActiveFilters ? t('training_scheduler.gpuPools.inventory.filters.count', '显示 {shown} / {total} 个节点', { shown: filteredNodes.length, total: nodes.length }) : t('training_scheduler.gpuPools.inventory.badge', '{count} 个节点', { count: filteredNodes.length }) }}
            </v-chip>
          </div>
          <div class="scheduler-gpu-pools__filter-actions">
            <div class="scheduler-gpu-pools__quick-segments" role="group" :aria-label="t('training_scheduler.gpuPools.inventory.filters.aria', 'GPU 库存筛选')">
              <button type="button" class="scheduler-gpu-pools__segment-btn" :class="{ 'is-active': activeQuickSegment === 'all' }" @click="applyQuickSegment('all')">{{ t('training_scheduler.gpuPools.inventory.quickFilters.all', '全部节点') }}</button>
              <button type="button" class="scheduler-gpu-pools__segment-btn" :class="{ 'is-active': activeQuickSegment === 'withGpu' }" @click="applyQuickSegment('withGpu')">{{ t('training_scheduler.gpuPools.inventory.quickFilters.withGpu', '仅含 GPU') }}</button>
              <button type="button" class="scheduler-gpu-pools__segment-btn" :class="{ 'is-active': activeQuickSegment === 'schedulable' }" @click="applyQuickSegment('schedulable')">{{ t('training_scheduler.gpuPools.inventory.quickFilters.schedulable', '可调度') }}</button>
              <button type="button" class="scheduler-gpu-pools__segment-btn" :class="{ 'is-active': activeQuickSegment === 'offline' }" @click="applyQuickSegment('offline')">{{ t('training_scheduler.gpuPools.inventory.quickFilters.offline', '离线') }}</button>
            </div>
            <v-btn v-if="hasActiveFilters" class="scheduler-gpu-pools__filter-reset" variant="text" size="small" rounded="lg" prepend-icon="mdi-filter-remove-outline" @click="clearFilters">{{ t('training_scheduler.gpuPools.inventory.actions.clearFilters', '清除筛选') }}</v-btn>
            <v-btn class="scheduler-gpu-pools__mobile-filter-toggle" variant="outlined" size="small" rounded="lg" prepend-icon="mdi-filter-variant" :append-icon="filtersExpanded ? 'mdi-chevron-up' : 'mdi-chevron-down'" :aria-expanded="filtersExpanded" aria-controls="gpu-inventory-advanced-filters" @click="filtersExpanded = !filtersExpanded">
              {{ t('training_scheduler.gpuPools.inventory.filters.open', '筛选') }}
            </v-btn>
          </div>
        </div>

        <section class="scheduler-gpu-pools__filters" :aria-label="t('training_scheduler.gpuPools.inventory.filters.aria', 'GPU 库存筛选')">
          <div class="scheduler-gpu-pools__filter-fields">
            <v-text-field
              v-model="search"
              class="scheduler-gpu-pools__search"
              prepend-inner-icon="mdi-magnify"
              :placeholder="t('training_scheduler.gpuPools.inventory.filters.search', '搜索节点、型号或资源池')"
              :aria-label="t('training_scheduler.gpuPools.inventory.filters.search', '搜索节点、型号或资源池')"
              variant="outlined"
              density="compact"
              hide-details
              clearable
            />
            <v-select
              v-model="statusFilter"
              class="scheduler-gpu-pools__status"
              :items="statusOptions"
              :aria-label="t('training_scheduler.gpuPools.inventory.filters.status', '节点状态')"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="compact"
              hide-details
            />
            <div id="gpu-inventory-advanced-filters" class="scheduler-gpu-pools__advanced-filters" :class="{ 'scheduler-gpu-pools__advanced-filters--expanded': filtersExpanded }">
              <v-select
                v-model="vendorFilter"
                class="scheduler-gpu-pools__advanced-filter"
                :items="vendorOptions"
                :aria-label="t('training_scheduler.gpuPools.inventory.filters.vendor', '厂商')"
                item-title="title"
                item-value="value"
                variant="outlined"
                density="compact"
                hide-details
              />
              <v-select
                v-model="modelFilter"
                class="scheduler-gpu-pools__advanced-filter"
                :items="modelOptions"
                :aria-label="t('training_scheduler.gpuPools.inventory.filters.model', 'GPU 型号')"
                item-title="title"
                item-value="value"
                variant="outlined"
                density="compact"
                hide-details
              />
              <v-select
                v-model="schedulabilityFilter"
                class="scheduler-gpu-pools__advanced-filter"
                :items="schedulabilityOptions"
                :aria-label="t('training_scheduler.gpuPools.inventory.filters.schedulability', '调度状态')"
                item-title="title"
                item-value="value"
                variant="outlined"
                density="compact"
                hide-details
              />
              <v-select
                v-model="resourcePoolFilter"
                class="scheduler-gpu-pools__pool-filter"
                :items="resourcePoolOptions"
                :aria-label="t('training_scheduler.gpuPools.inventory.filters.resourcePool', '资源池')"
                item-title="title"
                item-value="value"
                variant="outlined"
                density="compact"
                hide-details
              />
            </div>
          </div>
        </section>

        <div v-if="canManage && selectedNodeIds.length" class="scheduler-gpu-pools__batch-bar" role="region" :aria-label="t('training_scheduler.gpuPools.batch.selectedCount', '已选 {count} 台节点（含 {gpuCount} 台 GPU 节点）', { count: selectedNodeIds.length, gpuCount: selectedGpuNodeIds.length })">
          <div class="scheduler-gpu-pools__batch-info">
            <v-icon icon="mdi-checkbox-multiple-marked-outline" size="18" color="primary" aria-hidden="true" />
            <span class="text-body-2 font-weight-medium">{{ t('training_scheduler.gpuPools.batch.selectedCount', '已选 {count} 台节点（含 {gpuCount} 台 GPU 节点）', { count: selectedNodeIds.length, gpuCount: selectedGpuNodeIds.length }) }}</span>
          </div>
          <div class="scheduler-gpu-pools__batch-actions">
            <v-btn size="x-small" rounded="lg" color="primary" variant="tonal" prepend-icon="mdi-folder-plus-outline" :disabled="batchBusy" @click="openBatchPoolDialog('add')">{{ t('training_scheduler.gpuPools.batch.addToPool', '批量加入资源池') }}</v-btn>
            <v-btn v-if="pools.length" size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-folder-remove-outline" :disabled="batchBusy" @click="openBatchPoolDialog('remove')">{{ t('training_scheduler.gpuPools.batch.removeFromPool', '批量移出资源池') }}</v-btn>
            <v-btn size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-plus" :disabled="batchBusy" @click="createPoolFromSelection">{{ t('training_scheduler.gpuPools.batch.createPoolFromSelection', '新建资源池') }}</v-btn>
            <v-menu>
              <template #activator="{ props }">
                <v-btn v-bind="props" size="x-small" rounded="lg" color="warning" variant="tonal" prepend-icon="mdi-wrench-outline" append-icon="mdi-chevron-down" :loading="batchBusy" :disabled="batchBusy">{{ t('training_scheduler.gpuPools.batch.maintenance', '批量维护状态') }}</v-btn>
              </template>
              <v-list density="compact">
                <v-list-item prepend-icon="mdi-check-circle-outline" :title="t('training_scheduler.gpuPools.actions.setOnline', '设为在线')" @click="applyBatchDeviceState('online')" />
                <v-list-item prepend-icon="mdi-pause-circle-outline" :title="t('training_scheduler.gpuPools.actions.setDrain', '暂停调度')" @click="applyBatchDeviceState('drain')" />
                <v-list-item prepend-icon="mdi-close-circle-outline" :title="t('training_scheduler.gpuPools.actions.setOffline', '设为离线')" @click="applyBatchDeviceState('offline')" />
              </v-list>
            </v-menu>
            <v-btn size="x-small" rounded="lg" variant="text" :disabled="batchBusy" @click="clearNodeSelection">{{ t('training_scheduler.gpuPools.batch.clearSelection', '取消选择') }}</v-btn>
          </div>
        </div>

        <v-data-table v-if="!loadingPage || filteredNodes.length" v-model="selectedNodeIds" :show-select="canManage" class="scheduler-gpu-pools__table sm-list-table sm-list-table--page" :items="filteredNodes" :headers="headers" :loading="loadingPage" item-value="node_id" density="comfortable" hover @click:row="openNodeRow">
          <template #[`item.node`]="{ item }">
            <button type="button" class="scheduler-gpu-pools__node-link" @click.stop="openNode(item)">
              <span class="scheduler-gpu-pools__node-name-row">
                <span class="scheduler-gpu-pools__status-dot" :class="`is-${item.status}`" aria-hidden="true" />
                <span class="font-weight-semibold">{{ item.name || t('training_scheduler.gpuPools.labels.unnamedNode', '未命名节点') }}</span>
              </span>
              <span class="text-caption text-medium-emphasis">{{ statusLabel(item.status) }}</span>
            </button>
          </template>
          <template #[`item.cpu`]="{ item }">{{ item.cpu_model || item.architecture || '—' }}<div v-if="item.cpu_count" class="text-caption">{{ item.cpu_count }} vCPU</div></template>
          <template #[`item.memory`]="{ item }">{{ gibRange(item.free_memory_bytes, item.memory_bytes) }}</template>
          <template #[`item.storage`]="{ item }">{{ gibRange(item.free_storage_bytes, item.storage_total_bytes) }}</template>
          <template #[`item.spec`]="{ item }">
            <span v-if="hasGpuDevices(item)" class="scheduler-gpu-pools__wrap-text font-weight-medium">{{ displaySpecSummary(item) }}</span>
            <span v-else class="text-caption text-medium-emphasis">{{ t('training_scheduler.gpuPools.inventory.labels.noGpuShort', '无 GPU') }}</span>
          </template>
          <template #[`item.capacity`]="{ item }">
            <div v-if="hasGpuDevices(item)" class="scheduler-gpu-pools__cap-cell">
              <div class="scheduler-gpu-pools__cap-text">
                <strong :class="item.idle_gpus > 0 ? 'text-success' : 'text-medium-emphasis'">{{ item.idle_gpus }}</strong>
                <span class="text-medium-emphasis"> / {{ item.total_gpus }}</span>
              </div>
              <v-progress-linear :model-value="nodeIdlePercent(item)" :color="item.idle_gpus > 0 ? 'success' : 'default'" height="4" rounded />
            </div>
            <span v-else class="text-medium-emphasis">—</span>
          </template>
          <template #[`item.schedulability`]="{ item }">
            <v-chip size="x-small" :color="item.schedulable ? 'success' : item.status === 'offline' ? 'default' : 'warning'" variant="tonal">{{ schedulingReasonLabel(item.scheduling_reason) }}</v-chip>
          </template>
          <template #[`item.resource_pools`]="{ item }">
            <div v-if="item.resource_pools.length" class="d-flex flex-wrap ga-1">
              <v-chip v-for="pool in item.resource_pools" :key="pool" size="x-small" variant="tonal" :color="resourcePoolFilter === pool ? 'info' : 'primary'" @click.stop="applyPoolNameFilter(pool)">{{ pool }}</v-chip>
            </div>
            <span v-else class="text-caption text-medium-emphasis">{{ t('training_scheduler.gpuPools.inventory.labels.unassignedShort', '未分配') }}</span>
          </template>
          <template #[`item.last_heartbeat`]="{ item }">
            <span class="scheduler-gpu-pools__wrap-text text-caption scheduler-gpu-pools__mono" :class="{ 'text-medium-emphasis': displayHeartbeat(item.last_heartbeat) === '—' }">{{ displayHeartbeat(item.last_heartbeat) }}</span>
          </template>
          <template #[`item.actions`]="{ item }">
            <div class="sm-row-actions">
              <v-btn
                v-if="canManage && hasGpuDevices(item)"
                icon="mdi-wrench-outline"
                size="small"
                variant="text"
                rounded="lg"
                :aria-label="t('training_scheduler.gpuPools.inventory.actions.maintain', '维护状态')"
                :title="t('training_scheduler.gpuPools.inventory.actions.maintain', '维护状态')"
                @click.stop="openMaintenance(item)"
              />
              <v-btn icon="mdi-chevron-right" size="small" variant="text" rounded="lg" color="primary" :aria-label="t('training_scheduler.gpuPools.inventory.actions.detail', '查看详情')" :title="t('training_scheduler.gpuPools.inventory.actions.detail', '查看详情')" @click.stop="openNode(item)" />
            </div>
          </template>
          <template #no-data>
            <div class="scheduler-gpu-pools__empty pa-8">
              <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-nodes'" :width="124" />
              <div class="text-subtitle-1 font-weight-medium">{{ hasActiveFilters ? t('training_scheduler.gpuPools.inventory.empty.noMatchTitle', '没有匹配的节点') : t('training_scheduler.gpuPools.inventory.empty.title', '暂无 节点库存') }}</div>
              <div class="text-body-2 text-medium-emphasis mt-2">{{ hasActiveFilters ? t('training_scheduler.gpuPools.inventory.empty.noMatchDescription', '请调整搜索词或状态筛选。') : t('training_scheduler.gpuPools.inventory.empty.description', '节点上线并上报 GPU 后显示') }}</div>
              <v-btn v-if="hasActiveFilters" variant="text" color="primary" rounded="lg" class="mt-3" @click="clearFilters">{{ t('training_scheduler.gpuPools.inventory.actions.clearFilters', '清除筛选') }}</v-btn>
            </div>
          </template>
        </v-data-table>

        <div class="scheduler-gpu-pools__mobile-list">
          <v-alert v-if="loadingPage" type="info" variant="tonal" density="compact">{{ t('training_scheduler.gpuPools.inventory.loading', '正在读取 节点库存…') }}</v-alert>
          <div v-else-if="!filteredNodes.length" class="scheduler-gpu-pools__empty pa-6">
            <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-nodes'" :width="124" />
            <div class="text-subtitle-1 font-weight-medium">{{ hasActiveFilters ? t('training_scheduler.gpuPools.inventory.empty.noMatchTitle', '没有匹配的节点') : t('training_scheduler.gpuPools.inventory.empty.title', '暂无 节点库存') }}</div>
            <div class="text-body-2 text-medium-emphasis mt-2">{{ hasActiveFilters ? t('training_scheduler.gpuPools.inventory.empty.noMatchDescription', '请调整搜索词或状态筛选。') : t('training_scheduler.gpuPools.inventory.empty.description', '节点上线并上报 GPU 后显示') }}</div>
            <v-btn v-if="hasActiveFilters" variant="text" color="primary" rounded="lg" class="mt-2" @click="clearFilters">{{ t('training_scheduler.gpuPools.inventory.actions.clearFilters', '清除筛选') }}</v-btn>
          </div>
          <article v-for="node in filteredNodes" v-else :key="node.node_id" class="scheduler-gpu-pools__mobile-card" @click="openNode(node)">
            <div class="scheduler-gpu-pools__node-card-header">
              <div class="scheduler-gpu-pools__node-card-header-main">
                <v-checkbox-btn
                  v-if="canManage"
                  v-model="selectedNodeIds"
                  :value="node.node_id"
                  class="scheduler-gpu-pools__mobile-check"
                  density="compact"
                  @click.stop
                />
                <button type="button" class="scheduler-gpu-pools__node-name-row min-w-0 scheduler-gpu-pools__node-card-trigger" @click.stop="openNode(node)">
                  <span class="scheduler-gpu-pools__status-dot" :class="`is-${node.status}`" aria-hidden="true" />
                  <span class="scheduler-gpu-pools__node-card-name">{{ node.name || t('training_scheduler.gpuPools.labels.unnamedNode', '未命名节点') }}</span>
                </button>
              </div>
              <v-chip size="x-small" :color="statusColor(node.status)" variant="tonal">{{ statusLabel(node.status) }}</v-chip>
            </div>
            <dl class="scheduler-gpu-pools__mobile-meta">
              <div><dt>{{ t('training_scheduler.gpuPools.inventory.headers.vendor', '厂商') }}</dt><dd>{{ displayVendor(node) }}</dd></div>
              <div><dt>{{ t('training_scheduler.gpuPools.inventory.headers.model', 'GPU 型号') }}</dt><dd>{{ displayModels(node) }}</dd></div>
              <div><dt>{{ t('training_scheduler.gpuPools.inventory.headers.memory', '单卡显存') }}</dt><dd>{{ displayMemories(node) }}</dd></div>
              <div><dt>{{ t('training_scheduler.gpuPools.inventory.headers.capacity', '空闲 / 总数') }}</dt><dd>{{ hasGpuDevices(node) ? `${node.idle_gpus} / ${node.total_gpus}` : '—' }}</dd></div>
              <div class="scheduler-gpu-pools__node-meta-wide"><dt>{{ t('training_scheduler.gpuPools.inventory.headers.resourcePool', '资源池') }}</dt><dd>{{ node.resource_pools.length ? node.resource_pools.join(' / ') : t('training_scheduler.gpuPools.inventory.labels.unassignedShort', '未分配') }}</dd></div>
              <div class="scheduler-gpu-pools__node-meta-wide"><dt>{{ t('training_scheduler.gpuPools.inventory.headers.heartbeat', '最新心跳') }}</dt><dd>{{ displayHeartbeat(node.last_heartbeat) }}</dd></div>
            </dl>
            <div class="scheduler-gpu-pools__node-card-footer">
              <v-chip size="x-small" :color="node.schedulable ? 'success' : node.status === 'offline' ? 'default' : 'warning'" variant="tonal">{{ schedulingReasonLabel(node.scheduling_reason) }}</v-chip>
              <div class="sm-row-actions">
                <v-btn v-if="canManage && hasGpuDevices(node)" icon="mdi-wrench-outline" size="small" variant="text" rounded="lg" :aria-label="t('training_scheduler.gpuPools.inventory.actions.maintain', '维护状态')" @click.stop="openMaintenance(node)" />
                <v-btn icon="mdi-chevron-right" size="small" variant="text" rounded="lg" color="primary" :aria-label="t('training_scheduler.gpuPools.inventory.actions.detail', '查看详情')" @click.stop="openNode(node)" />
              </div>
            </div>
          </article>
        </div>
      </v-card>
    </template>

    <GpuInventoryNodeDetail
      v-model="nodeDrawerOpen"
      :node="selectedNode"
      :devices="catalogDevices"
      :can-manage="canManage"
      :saving-state="savingState"
      @set-device-state="handleDrawerDeviceState"
      @filter-pool="applyPoolNameFilter"
    />

    <v-dialog v-model="maintenanceDialogOpen" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_scheduler.gpuPools.deviceState.title', '设备维护状态') }}</v-card-title>
        <v-card-text class="scheduler-gpu-pools__state-form">
          <v-select
            v-model="deviceState.node_uuid"
            :items="selectableNodeOptions"
            :label="t('training_scheduler.gpuPools.deviceState.node', '节点')"
            item-title="title"
            item-value="value"
            density="comfortable"
            variant="outlined"
            hide-details="auto"
            required
          />
          <v-select
            v-model="deviceState.accelerator_id"
            :items="selectedNodeDeviceOptions"
            :label="t('training_scheduler.gpuPools.deviceState.device', 'GPU（可选）')"
            :placeholder="t('training_scheduler.gpuPools.deviceState.wholeNode', '整机全部 GPU')"
            item-title="title"
            item-value="accelerator_id"
            density="comfortable"
            variant="outlined"
            hide-details="auto"
            clearable
            :disabled="!deviceState.node_uuid"
          />
          <v-select
            v-model="deviceState.state"
            :items="stateOptions"
            :label="t('training_scheduler.gpuPools.deviceState.state', '状态')"
            density="comfortable"
            variant="outlined"
            hide-details="auto"
            required
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" rounded="lg" :disabled="savingState" @click="maintenanceDialogOpen = false">{{ t('training_scheduler.common.cancel', '取消') }}</v-btn>
          <v-btn color="warning" variant="flat" rounded="lg" :loading="savingState" :disabled="savingState || !deviceState.node_uuid" @click="applyDeviceState">{{ t('training_scheduler.gpuPools.actions.applyState', '应用状态') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="editorOpen" scrollable max-width="760">
      <v-card>
        <v-card-title class="d-flex align-center justify-space-between flex-wrap ga-2">
          <span>{{ editorMode === 'create' ? t('training_scheduler.gpuPools.editor.createTitle', '新建资源池') : t('training_scheduler.gpuPools.editor.editTitle', '编辑资源池') }}</span>
          <v-switch class="flex-grow-0 text-body-2" v-model="form.enabled" color="primary" density="compact" inset hide-details :label="t('training_scheduler.gpuPools.editor.enabled', '启用调度')" />
        </v-card-title>
        <v-card-text class="scheduler-gpu-pools__editor">
          <div class="scheduler-gpu-pools__editor-grid">
            <v-text-field
              v-model="form.name"
              autofocus
              maxlength="128"
              :label="t('training_scheduler.gpuPools.editor.name', '名称')"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              required
            />
            <v-text-field
              v-model="poolSlug"
              maxlength="64"
              :error-messages="slugError"
              :label="t('training_scheduler.gpuPools.editor.slug', '资源池标识')"
              :disabled="editorMode === 'edit'"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              required
            />
          </div>
          <v-textarea v-model="form.description" :label="t('training_scheduler.gpuPools.editor.description', '描述')" variant="outlined" density="comfortable" hide-details="auto" rows="2" auto-grow />
          <v-divider />
          <v-alert v-if="!selectableNodeOptions.length" type="warning" variant="tonal" density="compact">{{ t('training_scheduler.gpuPools.editor.catalogUnavailable', '暂无可配置节点') }}</v-alert>
          <div class="scheduler-gpu-pools__node-picker">
            <div class="d-flex align-center justify-space-between flex-wrap ga-1">
              <strong class="text-body-2 font-weight-medium">{{ t('training_scheduler.gpuPools.editor.whole', '节点成员') }}</strong>
              <v-btn v-if="selectableNodeOptions.length" size="small" rounded="lg" variant="tonal" color="primary" prepend-icon="mdi-check-all" :disabled="!hasSelectableOnlineGpuNodes" @click="selectAllOnlineNodes">{{ t('training_scheduler.gpuPools.editor.selectAllOnline', '全选在线 GPU 节点') }}</v-btn>
            </div>
            <v-autocomplete prepend-inner-icon="mdi-cpu-64-bit" :model-value="form.cpuMembers" @update:model-value="setCpuNodes" :items="cpuOptions" :item-props="cpuNodeMemberItemProps" :label="t('training_core.poolCpu', '仅 CPU 算力')" item-title="title" item-value="value" variant="outlined" density="comfortable" hide-details="auto" multiple chips closable-chips clearable />
            <v-autocomplete prepend-inner-icon="mdi-server" :model-value="form.nodeMembers" @update:model-value="setWholeNodes" :items="editorNodeOptions" :item-props="nodeMemberItemProps" :label="t('training_scheduler.gpuPools.editor.nodeMembers', '整机成员')" item-title="title" item-value="value" variant="outlined" density="comfortable" hide-details="auto" multiple chips closable-chips clearable />
          </div>
          <div class="scheduler-gpu-pools__node-picker">
            <strong class="text-body-2 font-weight-medium">{{ t('training_scheduler.gpuPools.editor.individual', '单独选择 GPU') }}</strong>
            <v-autocomplete prepend-inner-icon="mdi-expansion-card" :model-value="form.deviceMembers" @update:model-value="setDeviceMembers" :items="availableDevices" :item-props="deviceMemberItemProps" :label="t('training_scheduler.gpuPools.editor.deviceMembers', '指定 GPU 成员')" item-title="title" item-value="key" variant="outlined" density="comfortable" hide-details="auto" return-object multiple chips closable-chips clearable />
            <div v-if="catalogGpuModels.length" class="scheduler-gpu-pools__quick-chips">
              <v-btn
                v-for="item in catalogGpuModels"
                :key="item.model"
                size="small"
                rounded="lg"
                variant="outlined"
                prepend-icon="mdi-plus"
                @click="addDevicesByModel(item.model)"
              >
                {{ t('training_scheduler.gpuPools.editor.addByModel', '{model} · {count} 张', { model: item.model, count: item.count }) }}
              </v-btn>
            </div>
          </div>
        </v-card-text>
        <v-card-actions class="flex-wrap">
          <span aria-live="polite" class="text-caption text-medium-emphasis">{{ !form.cpuMembers.length && !form.nodeMembers.length && !form.deviceMembers.length ? t('training_scheduler.gpuPools.messages.memberRequired', '请至少选择一个节点或一张显卡') : t('training_scheduler.gpuPools.editor.selectedSummary', '已选 {nodes} 个节点、{devices} 张指定 GPU', { nodes: form.nodeMembers.length + form.cpuMembers.length, devices: form.deviceMembers.length }) }}</span>
          <div class="d-flex ga-2 ms-auto">
            <v-btn variant="text" rounded="lg" :disabled="savingPool" @click="editorOpen = false">{{ t('training_scheduler.common.cancel', '取消') }}</v-btn>
            <v-btn color="primary" variant="flat" rounded="lg" :loading="savingPool" :disabled="savingPool || !canSavePool" @click="savePool">{{ t('training_scheduler.common.save', '保存') }}</v-btn>
          </div>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="allocationOpen" max-width="980">
      <v-card>
        <v-card-title>{{ t('training_scheduler.gpuPools.allocations.title', '活跃分配：{pool}', { pool: allocationPool?.name || t('training_scheduler.gpuPools.labels.unknownPool', '未命名资源池') }) }}</v-card-title>
        <v-card-text>
          <v-alert v-if="allocationError" type="error" variant="tonal" class="mb-4">
            <div class="d-flex flex-wrap align-center justify-space-between ga-3">
              <span>{{ allocationError }}</span>
              <v-btn variant="text" size="small" rounded="lg" :disabled="loadingAllocations" @click="allocationPool && showAllocations(allocationPool)">{{ t('training_scheduler.gpuPools.messages.retry', '重试') }}</v-btn>
            </div>
          </v-alert>
          <v-data-table :items="allocations" :headers="allocationHeaders" :loading="loadingAllocations" item-value="id" density="compact" class="sm-list-table">
            <template #[`item.job_id`]="{ item }">
              <div class="d-flex align-center ga-2">
                <v-chip size="x-small" :color="item.job_id ? 'primary' : 'default'" variant="tonal">{{ allocationJobLabel(item) }}</v-chip>
                <template v-if="item.job_id">
                  <code class="scheduler-gpu-pools__mono text-caption" :title="item.job_id">{{ item.job_id.slice(0, 8) }}</code>
                  <v-btn
                    :icon="copiedJobId === item.job_id ? 'mdi-check' : 'mdi-content-copy'"
                    size="x-small"
                    variant="text"
                    :color="copiedJobId === item.job_id ? 'success' : 'default'"
                    :aria-label="t('training_scheduler.gpuPools.allocations.copyJobId', '复制任务 ID')"
                    @click="copyAllocationJobId(item.job_id)"
                  />
                </template>
              </div>
            </template>
            <template #[`item.node_uuid`]="{ item }">{{ nodeLabel(item.node_uuid) }}</template>
            <template #[`item.state`]="{ item }">
              <v-chip size="x-small" :color="gpuStateColor(item.state)" variant="tonal">{{ gpuStateLabel(item.state) }}</v-chip>
            </template>
            <template #[`item.reserved_at`]="{ item }">{{ displayHeartbeat(item.reserved_at) }}</template>
            <template #no-data>
              <div class="pa-6 text-center text-medium-emphasis text-body-2">{{ t('training_scheduler.gpuPools.allocations.empty', '当前资源池暂无活跃分配') }}</div>
            </template>
          </v-data-table>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" rounded="lg" @click="allocationOpen = false">{{ t('training_scheduler.common.close', '关闭') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="batchPoolDialogOpen" max-width="460">
      <v-card>
        <v-card-title>{{ batchPoolAction === 'add' ? t('training_scheduler.gpuPools.batch.addToPool', '批量加入资源池') : t('training_scheduler.gpuPools.batch.removeFromPool', '批量移出资源池') }}</v-card-title>
        <v-card-text class="scheduler-gpu-pools__state-form">
          <div class="text-caption text-medium-emphasis">
            {{ t('training_scheduler.gpuPools.batch.selectedCount', '已选 {count} 台节点（含 {gpuCount} 台 GPU 节点）', { count: selectedNodeIds.length, gpuCount: selectedGpuNodeIds.length }) }}
          </div>
          <v-select
            v-model="batchTargetPoolSlug"
            :items="poolTargetOptions"
            :label="t('training_scheduler.gpuPools.batch.selectTargetPool', '选择目标资源池')"
            item-title="title"
            item-value="value"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" rounded="lg" :disabled="batchBusy" @click="batchPoolDialogOpen = false">{{ t('training_scheduler.common.cancel', '取消') }}</v-btn>
          <v-btn color="primary" variant="flat" rounded="lg" :loading="batchBusy" :disabled="batchBusy || !batchTargetPoolSlug" @click="applyBatchPoolMembership">{{ t('training_scheduler.common.save', '保存') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<style scoped>
.scheduler-gpu-pools {
  display: grid;
  gap: 16px;
  color: rgb(var(--v-theme-on-background));
  container-type: inline-size;
  container-name: gpu-inventory;
}

.scheduler-gpu-pools__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 20px;
}

.scheduler-gpu-pools__header-copy {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px 14px;
  min-width: 0;
}

.scheduler-gpu-pools__title {
  margin: 0;
  font-size: 1.35rem;
  font-weight: 700;
  line-height: 1.3;
  color: rgb(var(--v-theme-on-background));
}

.scheduler-gpu-pools__sync {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.78rem;
  font-variant-numeric: tabular-nums;
}

.scheduler-gpu-pools__header-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
}

.scheduler-gpu-pools__alert {
  margin: 0;
}

/* 统一指标条：紧凑单条卡片，避免分卡边框拥挤或裁切 */
.scheduler-gpu-pools__summary {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.scheduler-gpu-pools__summary-card {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  padding: 14px 16px;
}

.scheduler-gpu-pools__summary-card + .scheduler-gpu-pools__summary-card {
  border-inline-start: 1px solid rgba(var(--v-border-color), 0.1);
}

.scheduler-gpu-pools__summary-icon {
  display: grid;
  place-items: center;
  width: 38px;
  height: 38px;
  flex: 0 0 38px;
  border-radius: var(--sm-radius, 8px);
}

.scheduler-gpu-pools__summary-icon--primary {
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.11);
}

.scheduler-gpu-pools__summary-icon--info {
  color: rgb(var(--v-theme-info));
  background: rgba(var(--v-theme-info), 0.12);
}

.scheduler-gpu-pools__summary-icon--success {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.12);
}

.scheduler-gpu-pools__summary-icon--warning {
  color: rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), 0.12);
}

.scheduler-gpu-pools__summary-copy {
  min-width: 0;
  flex: 1;
}

.scheduler-gpu-pools__summary-label {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.76rem;
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.scheduler-gpu-pools__summary-value-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-top: 3px;
  flex-wrap: wrap;
}

.scheduler-gpu-pools__summary-value {
  margin: 0 !important;
  font-size: 1.35rem !important;
  font-weight: 700 !important;
  line-height: 1.15 !important;
  font-variant-numeric: tabular-nums;
}

.scheduler-gpu-pools__summary-hint {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.72rem;
  white-space: nowrap;
}

.scheduler-gpu-pools__pools-card,
.scheduler-gpu-pools__inventory-card {
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: var(--sm-radius, 8px);
}

.scheduler-gpu-pools__section-header,
.scheduler-gpu-pools__inventory-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 16px;
  padding: 13px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
}

.scheduler-gpu-pools__section-title {
  margin: 0;
  font-size: 0.95rem;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.scheduler-gpu-pools__pools-empty {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 14px 18px;
}

.scheduler-gpu-pools__pools-empty-copy {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.scheduler-gpu-pools__pools-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
  padding: 16px 18px;
}

.scheduler-gpu-pools__pool-item {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-surface-variant), 0.22);
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.scheduler-gpu-pools__pool-item:hover {
  border-color: rgba(var(--v-theme-primary), 0.35);
}

.scheduler-gpu-pools__pool-item--selected {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.05);
}

.scheduler-gpu-pools__pool-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.scheduler-gpu-pools__pool-switch {
  flex: none;
}

.scheduler-gpu-pools__pool-switch :deep(.v-selection-control) {
  min-height: 24px;
}

.scheduler-gpu-pools__batch-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 10px 18px;
  border-bottom: 1px solid rgba(var(--v-theme-primary), 0.22);
  background: rgba(var(--v-theme-primary), 0.06);
}

.scheduler-gpu-pools__batch-info {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.scheduler-gpu-pools__batch-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.scheduler-gpu-pools__quick-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.scheduler-gpu-pools__pool-name {
  font-size: 0.92rem;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.scheduler-gpu-pools__pool-slug {
  font-family: var(--v-font-monospace, ui-monospace, monospace);
  font-size: 0.72rem;
  color: rgb(var(--v-theme-on-surface-variant));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.scheduler-gpu-pools__pool-capacity {
  display: grid;
  gap: 6px;
}

.scheduler-gpu-pools__pool-capacity-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}

.scheduler-gpu-pools__pool-capacity-num {
  font-size: 0.85rem;
  font-variant-numeric: tabular-nums;
}

.scheduler-gpu-pools__pool-alloc-sep {
  margin: 0 5px;
  color: rgb(var(--v-theme-on-surface-variant));
}

.scheduler-gpu-pools__members {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  min-height: 22px;
}

.scheduler-gpu-pools__pool-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  padding-top: 8px;
  margin-top: auto;
  border-top: 1px solid rgba(var(--v-border-color), 0.1);
}

.scheduler-gpu-pools__filter-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.scheduler-gpu-pools__quick-segments {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-surface-variant), 0.35);
}

.scheduler-gpu-pools__segment-btn {
  padding: 4px 10px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.76rem;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.scheduler-gpu-pools__segment-btn.is-active {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-primary));
  font-weight: 650;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.scheduler-gpu-pools__filters {
  padding: 12px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.1);
  background: rgba(var(--v-theme-on-surface), 0.015);
}

.scheduler-gpu-pools__filter-fields {
  display: grid;
  grid-template-columns: minmax(200px, 1.5fr) repeat(5, minmax(0, 1fr));
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.scheduler-gpu-pools__advanced-filters {
  display: contents;
}

.scheduler-gpu-pools__search,
.scheduler-gpu-pools__status,
.scheduler-gpu-pools__advanced-filter,
.scheduler-gpu-pools__pool-filter {
  min-width: 0;
}

.scheduler-gpu-pools__mobile-filter-toggle {
  display: none;
  flex: 0 0 auto;
}

.scheduler-gpu-pools__table :deep(th) {
  white-space: nowrap;
}

.scheduler-gpu-pools__table :deep(td) {
  vertical-align: middle;
}

.scheduler-gpu-pools__table :deep(tbody tr) {
  cursor: pointer;
}

.scheduler-gpu-pools__wrap-text {
  display: block;
  min-width: 0;
  overflow-wrap: anywhere;
  white-space: normal;
}

.scheduler-gpu-pools__node-link {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 124px;
  padding: 0;
  color: inherit;
  text-align: start;
  background: transparent;
  border: 0;
  cursor: pointer;
}

.scheduler-gpu-pools__node-link .scheduler-gpu-pools__node-name-row {
  white-space: nowrap;
}

.scheduler-gpu-pools__node-link:hover,
.scheduler-gpu-pools__node-card-header:hover {
  color: rgb(var(--v-theme-primary));
}

.scheduler-gpu-pools__node-name-row {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.scheduler-gpu-pools__status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: 0 0 8px;
  background: rgb(var(--v-theme-warning));
}

.scheduler-gpu-pools__status-dot.is-online {
  background: rgb(var(--v-theme-success));
}

.scheduler-gpu-pools__status-dot.is-offline {
  background: rgb(var(--v-theme-error));
}

.scheduler-gpu-pools__cap-cell {
  display: grid;
  gap: 4px;
  min-width: 86px;
}

.scheduler-gpu-pools__cap-text {
  font-size: 0.82rem;
  font-variant-numeric: tabular-nums;
}

.scheduler-gpu-pools__mono {
  font-family: var(--v-font-monospace, ui-monospace, monospace);
}

.scheduler-gpu-pools__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 180px;
  color: rgb(var(--v-theme-on-surface-variant));
  text-align: center;
}

.scheduler-gpu-pools__mobile-list {
  display: none;
}

.scheduler-gpu-pools__mobile-card {
  padding: 14px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.scheduler-gpu-pools__node-card-header {
  display: flex;
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  gap: 10px;
}

.scheduler-gpu-pools__node-card-header-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}

.scheduler-gpu-pools__node-card-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  text-align: start;
}

.scheduler-gpu-pools__mobile-check {
  flex: none;
  margin-inline-start: -6px;
}

.scheduler-gpu-pools__node-card-name {
  min-width: 0;
  overflow-wrap: anywhere;
  font-weight: 600;
}

.scheduler-gpu-pools__mobile-meta {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
  margin: 12px 0 0;
}

.scheduler-gpu-pools__mobile-meta dt {
  margin-bottom: 2px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.72rem;
}

.scheduler-gpu-pools__mobile-meta dd {
  min-width: 0;
  margin: 0;
  font-size: 0.84rem;
  overflow-wrap: anywhere;
}

.scheduler-gpu-pools__node-meta-wide {
  grid-column: 1 / -1;
}

.scheduler-gpu-pools__node-card-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid rgba(var(--v-border-color), 0.1);
}

.scheduler-gpu-pools__state-form,
.scheduler-gpu-pools__editor {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  grid-auto-rows: max-content;
  gap: 18px;
}

.scheduler-gpu-pools__node-picker {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
}

.scheduler-gpu-pools__quick-chips :deep(.v-btn) {
  max-width: 100%;
  min-height: 32px;
  height: auto;
  padding-block: 6px;
}

.scheduler-gpu-pools__quick-chips :deep(.v-btn__content) {
  white-space: normal;
  overflow-wrap: anywhere;
  line-height: 1.4;
}

.scheduler-gpu-pools__editor-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  align-items: start;
  gap: 16px;
}

.min-w-0 {
  min-width: 0;
}

@container gpu-inventory (max-width: 1060px) {
  .scheduler-gpu-pools__filter-fields {
    grid-template-columns: minmax(0, 1.5fr) repeat(2, minmax(0, 1fr));
  }
}

@container gpu-inventory (max-width: 759px) {
  .scheduler-gpu-pools__summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .scheduler-gpu-pools__summary-card:nth-child(odd) {
    border-inline-start: 0;
  }

  .scheduler-gpu-pools__summary-card:nth-child(n + 3) {
    border-top: 1px solid rgba(var(--v-border-color), 0.1);
  }

  .scheduler-gpu-pools__filter-fields {
    grid-template-columns: minmax(0, 1fr) minmax(110px, 0.7fr);
  }

  .scheduler-gpu-pools__mobile-filter-toggle {
    display: inline-flex;
  }

  .scheduler-gpu-pools__advanced-filters {
    display: none;
    grid-column: 1 / -1;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }

  .scheduler-gpu-pools__advanced-filters--expanded {
    display: grid;
  }

  .scheduler-gpu-pools__table {
    display: none;
  }

  .scheduler-gpu-pools__mobile-list {
    display: grid;
    gap: 10px;
    padding: 12px;
  }
}

@container gpu-inventory (max-width: 599px) {
  .scheduler-gpu-pools__header {
    align-items: flex-start;
  }

  .scheduler-gpu-pools__header-actions {
    width: 100%;
    justify-content: flex-start;
  }

  .scheduler-gpu-pools__summary-card {
    padding: 12px;
    gap: 10px;
  }

  .scheduler-gpu-pools__summary-icon {
    width: 32px;
    height: 32px;
    flex-basis: 32px;
  }

  .scheduler-gpu-pools__summary-value {
    font-size: 1.2rem !important;
  }

  .scheduler-gpu-pools__quick-segments {
    width: 100%;
    overflow-x: auto;
  }

  .scheduler-gpu-pools__inventory-title,
  .scheduler-gpu-pools__section-header {
    padding: 12px 14px;
  }

  .scheduler-gpu-pools__filters,
  .scheduler-gpu-pools__batch-bar {
    padding: 10px 14px;
  }

  .scheduler-gpu-pools__pools-grid {
    grid-template-columns: 1fr;
    padding: 12px 14px;
  }
}
</style>
