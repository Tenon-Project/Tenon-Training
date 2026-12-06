const SCHEDULER_PLUGIN_PREFIX = '/api/plugins/training-scheduler'

function segment(value: string | number): string {
  return encodeURIComponent(String(value))
}

function path(...parts: Array<string | number>): string {
  return `${SCHEDULER_PLUGIN_PREFIX}/${parts.map(segment).join('/')}`
}

export const schedulerEndpoints = {
  gpuPools: {
    list: (includeDisabled = false): string => (
      `${path('gpu-pools')}${includeDisabled ? '?include_disabled=1' : ''}`
    ),
    catalog: (): string => path('gpu-catalog'),
    capacity: (): string => path('gpu-pools', 'capacity'),
    upsert: (): string => path('gpu-pools', 'upsert'),
    delete: (slug: string): string => path('gpu-pools', slug, 'delete'),
    allocations: (slug: string): string => path('gpu-pools', slug, 'allocations'),
    setDeviceState: (): string => path('gpu-devices', 'state'),
  },
  gpuInventory: (): string => path('gpu-inventory'),
}
