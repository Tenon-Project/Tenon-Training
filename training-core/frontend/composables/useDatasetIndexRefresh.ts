import { onBeforeUnmount, ref, watch, type Ref } from 'vue'
import type { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingPolling } from './useTrainingPolling.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'

export function useDatasetIndexRefresh(
  apiCall: ReturnType<typeof useTrainingApi>['apiCall'],
  projectId: Ref<string>, active: Ref<boolean>, refresh: () => Promise<void>,
) {
  const pending = ref(new Map<string, { version: string; files: number; deadline: number }>())
  const failed = ref(false)
  let controller: AbortController | null = null
  let offset = 0
  const polling = useTrainingPolling(async () => {
    if (!active.value || !pending.value.size) return
    const scope = projectId.value
    const current = new AbortController()
    controller = current
    let changed = false
    try {
      const waiting = [...pending.value]
      const batch = Array.from({ length: Math.min(8, waiting.length) }, (_, index) => waiting[(offset + index) % waiting.length])
      offset = (offset + batch.length) % waiting.length
      for (const [id, expected] of batch) {
        if (Date.now() >= expected.deadline) {
          pending.value.delete(id)
          failed.value = true
          continue
        }
        const detail = await apiCall<{ latest_version_id?: string; latest_file_count?: number }>(client => client.get(
          trainingEndpoints.datasets.detail(id), { signal: current.signal },
        ), { silent: true })
        if (current.signal.aborted || scope !== projectId.value || pending.value.get(id) !== expected) return
        if (detail?.latest_version_id === expected.version && Number(detail.latest_file_count) >= expected.files) {
          pending.value.delete(id)
          changed = true
        }
      }
      if (changed) await refresh()
    } catch {
      if (scope !== projectId.value) return
    } finally {
      if (controller === current) controller = null
      polling.schedule(active.value && pending.value.size > 0)
    }
  }, { baseDelayMs: 1000, maxDelayMs: 15000, onInactive: () => controller?.abort() })
  function clear(): void {
    controller?.abort()
    polling.cancel()
    pending.value.clear()
    failed.value = false
    offset = 0
  }
  function track(value: Record<string, unknown> | null): void {
    if (!value || typeof value.dataset_id !== 'string' || typeof value.id !== 'string'
      || typeof value.index_expected_files !== 'number' || !Number.isInteger(value.index_expected_files)
      || value.index_expected_files < 1) return
    pending.value.set(value.dataset_id, { version: value.id, files: value.index_expected_files, deadline: Date.now() + 600000 })
    failed.value = false
    if (active.value) polling.restart()
  }
  watch(projectId, clear)
  watch(active, enabled => {
    if (enabled && pending.value.size) polling.restart()
    else { controller?.abort(); polling.cancel() }
  })
  onBeforeUnmount(clear)
  return { track, failed, isPending: (id: string) => pending.value.has(id) }
}
