export interface ClusterCapacitySnapshot {
  total_gpus_by_vendor: Record<string, number>
  free_gpus_by_vendor: Record<string, number>
  total_gpus: number
  free_gpus_total: number
  /** 可调度 CPU 任务的在线节点数（CPU 任务不占 GPU 设备，按节点计数）。 */
  cpu_nodes?: number
  by_node: ClusterCapacityNode[]
}

export interface ClusterCapacityNode {
  node_uuid?: string
  node_name?: string
  cpu_model?: string
  cpu_architecture?: string
  cpu_count?: number
  memory_bytes?: number
  free_cpu_count?: number
  free_memory_bytes?: number
  devices?: ClusterCapacityDevice[]
}

export interface ClusterCapacityDevice {
  vendor: string
  model: string
  memory_gb: number
  busy: boolean
}

export interface JobResourceSelection {
  /** 'gpu'（按设备目录匹配空闲卡）| 'cpu'（单节点执行槽，不占设备）。 */
  kind: 'gpu' | 'cpu'
  gpuCount: number
  vendor: string
  gpuModel?: string
  minMemoryGb: number
  manualNodes?: boolean
  nodes?: SelectedJobNode[]
  cpuModel?: string
  cpuArchitecture?: string
  cpuCores?: number
  memoryGib?: number
}

export interface SelectedJobNode {
  nodeId: string
  gpuCount: number
}
