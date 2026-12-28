export interface QueueGpuRequest {
  count?: number | string | null
  kind?: string | null
  vendor?: string | null
  model?: string | null
  architecture?: string | null
  memory_gb?: number | string | null
}

export interface QueueCapacityItem {
  vendor: string
  model: string | null
  key: string
  total_capacity: number
  idle_capacity: number
}

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : null
}
function text(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}
function numberField(value: unknown): number | string | null {
  if (typeof value !== 'number' && typeof value !== 'string') return null
  if (typeof value === 'string' && !value.trim()) return null
  return Number.isFinite(Number(value)) && Number(value) >= 0 ? value : null
}

/** Shared request parser for both queue snapshots and job detail. */
export function parseQueueGpuRequest(value: unknown): QueueGpuRequest | null {
  const row = record(value)
  if (!row) return null
  const parsed = {
    kind: text(row.kind), count: numberField(row.count), vendor: text(row.vendor),
    model: text(row.model), architecture: text(row.architecture),
    memory_gb: numberField(row.memory_gb ?? row.min_memory_gb),
  }
  return Object.values(parsed).some(v => v !== null) ? parsed : null
}

export function formatQueueGpuRequest(
  request: QueueGpuRequest | null | undefined,
  memoryLabel: (memory: number | string) => string,
): string {
  if (!request) return ''
  if (request.kind?.toLowerCase() === 'cpu' || request.vendor?.toLowerCase() === 'cpu') return 'CPU'
  const kind = request.model || [request.vendor, request.architecture].filter(Boolean).join(' ') || 'GPU'
  const count = request.count == null ? '' : `${request.count} × `
  const memory = request.memory_gb == null || Number(request.memory_gb) <= 0 ? '' : ` ${memoryLabel(request.memory_gb)}`
  return `${count}${kind}${memory}`.trim()
}

function exactCount(value: unknown): number | null {
  const parsed = numberField(value)
  if (parsed === null) return null
  const n = Number(parsed)
  return Number.isSafeInteger(n) ? n : null
}

/** Keep vendor totals authoritative. The API deliberately filters by_node details by ACL;
 * device rows account for known models only, while the undisclosed/unidentified remainder
 * stays in a separate vendor bucket. Never attribute that remainder to a requested model.
 */
export function parseQueueCapacity(value: unknown): QueueCapacityItem[] {
  const row = record(value)
  const totals = record(row?.total_gpus_by_vendor)
  const free = record(row?.free_gpus_by_vendor)
  if (!totals) return []
  const known = new Map<string, Map<string, QueueCapacityItem>>()
  const nodes = Array.isArray(row?.by_node) ? row.by_node : []
  for (const rawNode of nodes) {
    const node = record(rawNode)
    if (!Array.isArray(node?.devices)) continue
    for (const rawDevice of node.devices) {
      const dev = record(rawDevice)
      const vendor = text(dev?.vendor)
      const model = text(dev?.model)
      // Without an exact busy flag, even a known model cannot be safely split into idle/total.
      if (!vendor || !model || typeof dev?.busy !== 'boolean' || !Object.hasOwn(totals, vendor)) continue
      const buckets = known.get(vendor) ?? new Map<string, QueueCapacityItem>()
      if (!known.has(vendor)) known.set(vendor, buckets)
      const modelKey = model.toLowerCase()
      const bucket = buckets.get(modelKey) ?? {
        vendor, model, key: JSON.stringify([vendor, modelKey]), total_capacity: 0, idle_capacity: 0,
      }
      bucket.total_capacity++
      if (!dev.busy) bucket.idle_capacity++
      buckets.set(modelKey, bucket)
    }
  }
  const rows: QueueCapacityItem[] = []
  for (const [vendor, rawTotal] of Object.entries(totals)) {
    if (!vendor.trim()) continue
    const total = exactCount(rawTotal)
    const idle = free && Object.hasOwn(free, vendor) ? exactCount(free[vendor]) : 0
    if (total === null || idle === null || idle > total) continue
    const grouped = [...(known.get(vendor)?.values() ?? [])]
    const knownTotal = grouped.reduce((sum, item) => sum + item.total_capacity, 0)
    const knownIdle = grouped.reduce((sum, item) => sum + item.idle_capacity, 0)
    const residualTotal = total - knownTotal
    const residualIdle = idle - knownIdle
    // If visibility or an older snapshot makes the data inconsistent, do not show fictitious per-model amounts.
    if (residualTotal < 0 || residualIdle < 0 || residualIdle > residualTotal || !grouped.length) {
      rows.push({ vendor, model: null, key: JSON.stringify([vendor, null]), total_capacity: total, idle_capacity: idle })
      continue
    }
    rows.push(...grouped.sort((a, b) => (a.model || '').localeCompare(b.model || '')))
    if (residualTotal > 0) rows.push({ vendor, model: null, key: JSON.stringify([vendor, null]), total_capacity: residualTotal, idle_capacity: residualIdle })
  }
  return rows
}
