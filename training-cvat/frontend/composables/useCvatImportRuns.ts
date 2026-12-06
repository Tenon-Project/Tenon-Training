import { onUnmounted, ref, shallowRef, watch, type Ref } from 'vue'
import { useCvatApi } from './useCvatApi.ts'
import { cvatEndpoints } from './cvatEndpoints.ts'
import { parseCvatImportRunList } from './cvatImportParsers.ts'
import type { CvatImportRunSummary } from '../cvatImportTypes.ts'

export function useCvatImportRuns(projectId: Ref<string>) {
  const { apiCall } = useCvatApi()
  const runs = shallowRef<CvatImportRunSummary[]>([])
  const selectedRun = shallowRef<CvatImportRunSummary | null>(null)
  const detailOpen = ref(false)
  const loaded = ref(false)
  const loadError = ref(false)
  const busy = ref(false)
  let sequence = 0
  let controller: AbortController | null = null
  let destroyed = false

  function closeRun(): void {
    detailOpen.value = false
    selectedRun.value = null
  }

  function openRun(run: CvatImportRunSummary): void {
    const current = runs.value.find(item => item.id === run.id)
    if (!current) return
    selectedRun.value = current
    detailOpen.value = true
  }

  async function load(): Promise<void> {
    if (destroyed || busy.value) return
    const currentProject = projectId.value
    const requestSequence = ++sequence
    const request = new AbortController()
    controller = request
    busy.value = true
    const current = () => !destroyed && !request.signal.aborted && sequence === requestSequence && projectId.value === currentProject
    try {
      const result = await apiCall<unknown>(client => client.get(
        cvatEndpoints.imports(currentProject), { signal: request.signal },
      ), true)
      if (!current()) return
      const nextRuns = parseCvatImportRunList(result, currentProject)
      runs.value = nextRuns
      if (selectedRun.value) {
        const next = nextRuns.find(item => item.id === selectedRun.value?.id)
        if (next) selectedRun.value = next
        else closeRun()
      }
      loadError.value = false
    } catch {
      if (current()) loadError.value = true
    } finally {
      if (current()) {
        loaded.value = true
        busy.value = false
        controller = null
      }
    }
  }

  function stopRead(): void {
    sequence += 1
    controller?.abort()
    controller = null
    busy.value = false
  }

  watch(projectId, () => {
    stopRead()
    closeRun()
    runs.value = []
    loaded.value = false
    loadError.value = false
    void load()
  }, { immediate: true, flush: 'sync' })
  onUnmounted(() => {
    destroyed = true
    stopRead()
    closeRun()
  })
  return { runs, selectedRun, detailOpen, loaded, loadError, busy, load, openRun, closeRun }
}
