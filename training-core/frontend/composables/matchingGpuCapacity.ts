import type { ClusterCapacityNode, ClusterCapacitySnapshot, JobResourceSelection } from '../types/jobResources.ts'

export function matchesCompute(node: ClusterCapacityNode, selection: JobResourceSelection): boolean {
  const { cpuModel, cpuCores, memoryGib } = selection
  return (!cpuModel || node.cpu_model?.toLowerCase() === cpuModel.toLowerCase())
    && (cpuCores ?? 0) <= (node.free_cpu_count ?? 0)
    && (memoryGib ?? 0) * 1024 ** 3 <= (node.free_memory_bytes ?? 0)
}

export function matchingNodeGpuCapacity(node: ClusterCapacityNode, selection: JobResourceSelection): { free: number; total: number } {
  const { vendor, gpuModel, minMemoryGb } = selection
  if (!matchesCompute(node, selection)) return { free: 0, total: 0 }
  const devices = (node.devices || []).filter(device => (
    device.vendor.toLowerCase() === vendor.toLowerCase()
    && (!gpuModel || device.model.toLowerCase() === gpuModel.toLowerCase())
    && device.memory_gb >= minMemoryGb
  ))
  return { free: devices.filter(device => !device.busy).length, total: devices.length }
}

export function matchingGpuCapacity(
  capacity: ClusterCapacitySnapshot,
  selection: JobResourceSelection,
): { free: number; total: number; maxFreePerNode: number } {
  const { vendor, gpuModel, minMemoryGb } = selection
  if (!vendor) return { free: 0, total: 0, maxFreePerNode: 0 }
  if (!capacity.by_node.some(node => Array.isArray(node.devices))) {
    const hasDeviceConstraints = Boolean(gpuModel || minMemoryGb || selection.cpuModel || selection.cpuCores || selection.memoryGib)
    const free = hasDeviceConstraints ? 0 : capacity.free_gpus_by_vendor[vendor] || 0
    const total = hasDeviceConstraints ? 0 : capacity.total_gpus_by_vendor[vendor] || 0
    return { free, total, maxFreePerNode: free }
  }
  let free = 0
  let total = 0
  let maxFreePerNode = 0
  for (const node of capacity.by_node) {
    const matching = matchingNodeGpuCapacity(node, selection)
    free += matching.free
    total += matching.total
    maxFreePerNode = Math.max(maxFreePerNode, matching.free)
  }
  return { free, total, maxFreePerNode }
}
