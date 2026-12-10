import { describe, expect, it } from 'vitest'
import {
  parseGpuCatalog,
  parseGpuInventory,
  parseResourcePoolCapacity,
  parseResourcePoolList,
} from '../../../../frontend/composables/gpuPoolParsers.ts'

const pool = {
  pool_id: 'pool-1',
  slug: 'main',
  name: 'Main GPU pool',
  description: '',
  enabled: true,
  accelerator_backend: 'cuda',
  vendor: 'NVIDIA',
  architecture: 'Ada',
  generation: 'Ada',
  sdk_family: 'cuda',
  min_sdk_version: '',
  min_compute_capability: '',
  sdk_versions: [],
  compute_capabilities: [],
  max_gpus_per_node: 8,
  node_uuids: ['node-1'],
  devices: [{ node_uuid: 'node-1', accelerator_id: 'gpu-0' }],
}

describe('GPU pool response parsers', () => {
  it('rejects the former Runtime Pool field instead of treating it as physical GPU pool membership', () => {
    expect(() => parseGpuInventory({
      nodes: [{ node_id: 'node-1', name: 'Node', status: 'online', devices: [], total_gpus: 0, idle_gpus: 0,
        schedulable: false, scheduling_reason: 'no_gpu', runtime_pools: [], last_heartbeat: null }],
      summary: { node_count: 1, gpu_total: 0, gpu_idle: 0, schedulable_node_count: 0 }, last_sync_at: '2026-10-15T00:00:00Z',
    })).toThrow('invalid GPU inventory response')
  })

  it('rejects a summary that does not match the returned inventory', () => {
    expect(() => parseGpuInventory({
      nodes: [], summary: { node_count: 1, gpu_total: 5, gpu_idle: 0, schedulable_node_count: 0 },
      last_sync_at: '2026-10-15T00:00:00Z',
    })).toThrow('inconsistent GPU inventory response')
  })

  it.each(['0', -1, 0.5, null, false])('rejects invalid schedulable node counts: %s', count => {
    expect(() => parseGpuInventory({ nodes: [], summary: { node_count: 0, gpu_total: 0, gpu_idle: 0, schedulable_node_count: count }, last_sync_at: '2026-10-15T00:00:00Z' })).toThrow('invalid GPU inventory response')
  })
  it('accept the real list and catalog envelopes', () => {
    expect(parseResourcePoolList({ list: [pool] })[0]).toMatchObject({ slug: 'main', total_capacity: 0 })
    expect(parseResourcePoolCapacity({ list: [{ slug: 'main', name: 'Main GPU pool', total_capacity: 1, idle_capacity: 1, active_allocations: 0 }] })).toHaveLength(1)
    expect(parseGpuCatalog({ nodes: [{ node_id: 'node-1', name: 'Node 1', status: 'online' }], devices: [] }).nodes).toHaveLength(1)
  })

  it('reject malformed responses instead of rendering zero capacity', () => {
    expect(() => parseResourcePoolList(null)).toThrow('invalid GPU resource pool list response')
    expect(() => parseResourcePoolCapacity({ list: null })).toThrow('invalid GPU resource pool capacity response')
    expect(() => parseGpuCatalog({ nodes: [], devices: [{ accelerator_id: 'gpu-0' }] })).toThrow('invalid GPU catalog response')
    expect(() => parseGpuInventory({ nodes: [], summary: { node_count: 0, gpu_total: 0, gpu_idle: 0, schedulable_node_count: 0 }, last_sync_at: 'now', extra: true })).toThrow('invalid GPU inventory response')
  })

  it('parses the node inventory projection without accepting unknown fields', () => {
    const result = parseGpuInventory({
      nodes: [{
        node_id: 'node-1', name: 'GPU node 1', status: 'online',
        devices: [{ vendor: 'NVIDIA', model: 'A100', memory_gb: 80, total_count: 4, idle_count: 2 }],
        total_gpus: 4, idle_gpus: 2, schedulable: true, scheduling_reason: 'schedulable',
        resource_pools: ['main'], last_heartbeat: null,
      }],
      summary: { node_count: 1, gpu_total: 4, gpu_idle: 2, schedulable_node_count: 1 },
      last_sync_at: '2026-09-08T00:00:00+00:00',
    })

    expect(result.nodes[0].devices[0].idle_count).toBe(2)
    expect(result.summary.gpu_total).toBe(4)
  })
})
