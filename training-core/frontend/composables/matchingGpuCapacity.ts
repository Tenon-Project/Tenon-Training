import type { ClusterCapacityNode, ClusterCapacitySnapshot, JobResourceSelection } from '../types/jobResources.ts'

const archAliases: Record<string, string> = { amd64: 'x86_64', x64: 'x86_64', 'x86-64': 'x86_64', arm64: 'aarch64', arm64v8: 'aarch64', loong64: 'loongarch64' }
const knownArchitectures = new Set(['x86_64', 'i386', 'i686', 'aarch64', 'arm', 'armv7l', 'loongarch64', 'riscv64', 'ppc64le', 's390x'])
export function normalizeCpuArchitecture(value: string | undefined): string {
  const arch = (value || '').trim().toLowerCase()
  return archAliases[arch] || arch
}

export function nodeCpuArchitecture(node: ClusterCapacityNode): string {
  const legacy = normalizeCpuArchitecture(node.cpu_model)
  return normalizeCpuArchitecture(node.cpu_architecture) || (knownArchitectures.has(legacy) ? legacy : '')
}

export function nodeCpuModel(node: ClusterCapacityNode): string {
  const model = (node.cpu_model || '').trim()
  return knownArchitectures.has(normalizeCpuArchitecture(model)) || normalizeCpuArchitecture(model) === nodeCpuArchitecture(node) ? '' : model
}

function matchesCpuIdentity(node: ClusterCapacityNode, selection: JobResourceSelection): boolean {
  const selectedModel = normalizeCpuArchitecture(selection.cpuModel)
  const modelMatches = !selection.cpuModel
    || (knownArchitectures.has(selectedModel) ? nodeCpuArchitecture(node) === selectedModel
      : nodeCpuModel(node).toLowerCase() === selection.cpuModel.toLowerCase())
  return modelMatches && (!selection.cpuArchitecture || nodeCpuArchitecture(node) === normalizeCpuArchitecture(selection.cpuArchitecture))
}

export function matchesCompute(node: ClusterCapacityNode, selection: JobResourceSelection): boolean {
  const { cpuCores, memoryGib } = selection
  return matchesCpuIdentity(node, selection)
    && (cpuCores ?? 0) <= (node.free_cpu_count ?? 0)
    && (memoryGib ?? 0) * 1024 ** 3 <= (node.free_memory_bytes ?? 0)
}

export function matchesComputeTotal(node: ClusterCapacityNode, selection: JobResourceSelection): boolean {
  const { cpuCores, memoryGib } = selection
  return matchesCpuIdentity(node, selection)
    && (cpuCores ?? 0) <= (node.cpu_count ?? node.free_cpu_count ?? 0)
    && (memoryGib ?? 0) * 1024 ** 3 <= (node.memory_bytes ?? node.free_memory_bytes ?? 0)
}

export function matchingNodeGpuCapacity(node: ClusterCapacityNode, selection: JobResourceSelection): { free: number; total: number } {
  const { vendor, gpuModel, minMemoryGb } = selection
  if (!matchesComputeTotal(node, selection)) return { free: 0, total: 0 }
  const devices = (node.devices || []).filter(device => (
    device.vendor.toLowerCase() === vendor.toLowerCase()
    && (!gpuModel || device.model.toLowerCase() === gpuModel.toLowerCase())
    && device.memory_gb >= minMemoryGb
  ))
  return { free: matchesCompute(node, selection) ? devices.filter(device => !device.busy).length : 0, total: devices.length }
}

export function matchingGpuCapacity(
  capacity: ClusterCapacitySnapshot,
  selection: JobResourceSelection,
): { free: number; total: number; maxFreePerNode: number; maxTotalPerNode: number } {
  const { vendor, gpuModel, minMemoryGb } = selection
  if (!vendor) return { free: 0, total: 0, maxFreePerNode: 0, maxTotalPerNode: 0 }
  if (!capacity.by_node.some(node => Array.isArray(node.devices))) {
    const hasDeviceConstraints = Boolean(gpuModel || minMemoryGb || selection.cpuModel || selection.cpuArchitecture || selection.cpuCores || selection.memoryGib)
    const free = hasDeviceConstraints ? 0 : capacity.free_gpus_by_vendor[vendor] || 0
    const total = hasDeviceConstraints ? 0 : capacity.total_gpus_by_vendor[vendor] || 0
    return { free, total, maxFreePerNode: free, maxTotalPerNode: total }
  }
  let free = 0
  let total = 0
  let maxFreePerNode = 0
  let maxTotalPerNode = 0
  for (const node of capacity.by_node) {
    const matching = matchingNodeGpuCapacity(node, selection)
    free += matching.free
    total += matching.total
    maxFreePerNode = Math.max(maxFreePerNode, matching.free)
    maxTotalPerNode = Math.max(maxTotalPerNode, matching.total)
  }
  return { free, total, maxFreePerNode, maxTotalPerNode }
}
