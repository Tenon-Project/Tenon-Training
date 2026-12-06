import { onUnmounted, ref, shallowRef, watch, type Ref } from 'vue'
import { cvatEndpoints } from './cvatEndpoints.ts'
import { useCvatApi } from './useCvatApi.ts'
import { parseCvatConnection, parseCvatConnectionList } from './cvatConnectionParsers.ts'
import type { CvatConnectionSummary } from '../cvatConnectionTypes.ts'

export function useCvatConnections(projectId: Ref<string>) {
  const { apiCall } = useCvatApi()
  const connections = shallowRef<CvatConnectionSummary[]>([])
  const selectedConnection = shallowRef<CvatConnectionSummary | null>(null)
  const detailsOpen = ref(false)
  const loaded = ref(false)
  const loadError = ref(false)
  const busy = ref(false)
  let sequence = 0
  let destroyed = false
  let controller: AbortController | null = null
  let pending: Promise<boolean> | null = null

  function closeDetails(): void {
    detailsOpen.value = false
    selectedConnection.value = null
  }

  function openDetails(connection: CvatConnectionSummary): void {
    const current = connections.value.find(item => item.id === connection.id)
    if (!current || loadError.value) return
    selectedConnection.value = current
    detailsOpen.value = true
  }

  function replaceConnection(value: unknown): void {
    const connection = parseCvatConnection(value, projectId.value)
    const exists = connections.value.some(item => item.id === connection.id)
    if (!exists) return
    stopRead()
    connections.value = connections.value.map(item => item.id === connection.id ? connection : item)
    if (selectedConnection.value?.id === connection.id) selectedConnection.value = connection
  }

  function stopRead(): void {
    sequence += 1
    controller?.abort()
    controller = null
    pending = null
    busy.value = false
  }

  function load(options: { preserveOnError?: boolean; force?: boolean } = {}): Promise<boolean> {
    if (destroyed) return Promise.resolve(false)
    if (pending && !options.force) return pending
    stopRead()
    const scope = projectId.value
    const requestSequence = ++sequence
    const request = new AbortController()
    controller = request
    busy.value = true
    const current = () => !destroyed && !request.signal.aborted && sequence === requestSequence && projectId.value === scope
    pending = (async () => {
      try {
        const result = await apiCall<unknown>(client => client.get(cvatEndpoints.connections(scope), { signal: request.signal }), true)
        if (!current()) return false
        const items = parseCvatConnectionList(result, scope)
        connections.value = items
        if (selectedConnection.value) {
          const selected = items.find(item => item.id === selectedConnection.value?.id)
          if (selected) selectedConnection.value = selected
          else closeDetails()
        }
        loadError.value = false
        return true
      } catch {
        if (current()) {
          if (!options.preserveOnError) { connections.value = []; closeDetails() }
          loadError.value = true
        }
        return false
      } finally {
        if (current()) { loaded.value = true; busy.value = false; controller = null; pending = null }
      }
    })()
    return pending
  }

  watch(projectId, () => {
    stopRead()
    closeDetails()
    connections.value = []
    loaded.value = false
    loadError.value = false
    void load()
  }, { immediate: true, flush: 'sync' })
  onUnmounted(() => { destroyed = true; stopRead(); closeDetails() })
  return { connections, selectedConnection, detailsOpen, loaded, loadError, busy, load, openDetails, closeDetails, replaceConnection }
}
