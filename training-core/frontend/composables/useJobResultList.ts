import { ref, shallowRef, type Ref, type ShallowRef } from 'vue'
import { trainingApiErrorStatus } from './useTrainingApi.ts'

export type JobResultAccessError = 'denied' | 'missing' | null

export interface JobResultListState<TItem> {
  items: ShallowRef<TItem[]>
  loading: Ref<boolean>
  loadError: Ref<boolean>
  accessError: Ref<JobResultAccessError>
  load: (read: () => Promise<{ list?: TItem[] } | null>, signal?: AbortSignal) => Promise<void>
  reset: () => void
}

export function useJobResultList<TItem>(): JobResultListState<TItem> {
  const items = shallowRef<TItem[]>([])
  const loading = ref(false)
  const loadError = ref(false)
  const accessError = ref<JobResultAccessError>(null)
  let latestRequest = 0

  async function load(read: () => Promise<{ list?: TItem[] } | null>, signal?: AbortSignal): Promise<void> {
    const request = ++latestRequest
    loading.value = true
    try {
      const response = await read()
      if (signal?.aborted || request !== latestRequest) return
      if (!response || !Array.isArray(response.list)) throw new Error('Invalid result list')
      items.value = response.list
      loadError.value = false
      accessError.value = null
    } catch (error: unknown) {
      if (signal?.aborted || request !== latestRequest) return
      const status = trainingApiErrorStatus(error)
      if (status === 401 || status === 403 || status === 404) {
        items.value = []
        accessError.value = status === 404 ? 'missing' : 'denied'
      }
      loadError.value = true
    } finally {
      if (request === latestRequest) loading.value = false
    }
  }

  function reset(): void {
    latestRequest += 1
    items.value = []
    loading.value = false
    loadError.value = false
    accessError.value = null
  }

  return { items, loading, loadError, accessError, load, reset }
}
