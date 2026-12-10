import { useSchedulerI18n } from './useSchedulerI18n.ts'
import type { GpuInventoryNode } from './gpuPoolParsers.ts'

export function useGpuInventoryPresentation() {
  const { t } = useSchedulerI18n()
  function statusLabel(status: string): string {
    if (status === 'online') return t('training_scheduler.gpuPools.nodeStates.online', '在线')
    if (status === 'offline') return t('training_scheduler.gpuPools.nodeStates.offline', '离线')
    return t('training_scheduler.gpuPools.nodeStates.unknown', '状态未知')
  }
  function statusColor(status: string): string { return status === 'online' ? 'success' : status === 'offline' ? 'error' : 'warning' }
  function schedulingReasonLabel(reason: string): string {
    const key = `training_scheduler.gpuPools.inventory.reasons.${reason}`
    if (reason === 'schedulable') return t(key, '可调度')
    if (reason === 'node_offline') return t(key, '节点不在线')
    if (reason === 'no_gpu') return t(key, '未发现 GPU 库存')
    if (reason === 'no_idle_gpu') return t(key, '暂无空闲 GPU')
    return t('training_scheduler.gpuPools.inventory.reasons.unknown', '暂时无法判断')
  }
  function formatMemory(memoryGb: number): string {
    if (!Number.isFinite(memoryGb) || memoryGb <= 0) return t('training_scheduler.gpuPools.labels.memoryUnknown', '显存未知')
    return t('training_scheduler.gpuPools.labels.memoryGb', '{value} GB', { value: memoryGb.toLocaleString(undefined, { maximumFractionDigits: 1 }) })
  }
  function formatHeartbeat(value: string | null): string {
    if (!value) return t('training_scheduler.gpuPools.inventory.labels.noHeartbeat', '心跳时间未知')
    const timestamp = Date.parse(value)
    if (!Number.isFinite(timestamp)) return t('training_scheduler.gpuPools.inventory.labels.noHeartbeat', '心跳时间未知')
    return new Date(timestamp).toLocaleString()
  }
  function nodeVendor(node: GpuInventoryNode): string {
    const vendors = Array.from(new Set(node.devices.map(device => device.vendor.trim()).filter(Boolean)))
    return vendors.join(' / ') || t('training_scheduler.gpuPools.labels.unknownVendor', '未知厂商')
  }
  function nodeModels(node: GpuInventoryNode): string {
    const models = Array.from(new Set(node.devices.map(device => device.model.trim()).filter(Boolean)))
    return models.join(' / ') || t('training_scheduler.gpuPools.labels.unknownGpu', '未知 GPU')
  }
  function nodeMemories(node: GpuInventoryNode): string {
    const memories = Array.from(new Set(node.devices.map(device => formatMemory(device.memory_gb))))
    return memories.join(' / ') || t('training_scheduler.gpuPools.labels.memoryUnknown', '显存未知')
  }
  function resourcePoolLabel(node: GpuInventoryNode): string {
    return node.resource_pools.length ? node.resource_pools.join(' / ') : t('training_scheduler.gpuPools.inventory.labels.unassignedPool', '未绑定 GPU 资源池')
  }

  return { statusLabel, statusColor, schedulingReasonLabel, formatMemory, formatHeartbeat, nodeVendor, nodeModels, nodeMemories, resourcePoolLabel }
}
