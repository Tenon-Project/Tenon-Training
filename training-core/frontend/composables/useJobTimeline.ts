import { ref, shallowRef, type Ref, type ShallowRef } from 'vue'

interface TimelineData {
  timeline: unknown[]
  diagnostics: unknown[]
}

export interface JobTimelineState<TData> {
  data: ShallowRef<TData | null>
  loading: Ref<boolean>
  loadError: Ref<boolean>
  load: (read: () => Promise<TData | null>, signal?: AbortSignal) => Promise<void>
  reset: () => void
}

export function useJobTimeline<TData extends TimelineData>(): JobTimelineState<TData> {
  const data: ShallowRef<TData | null> = shallowRef(null)
  const loading = ref(false)
  const loadError = ref(false)
  let latestRequest = 0

  async function load(read: () => Promise<TData | null>, signal?: AbortSignal): Promise<void> {
    const request = ++latestRequest
    loading.value = true
    try {
      const response = await read()
      if (signal?.aborted || request !== latestRequest) return
      if (!response || !Array.isArray(response.timeline) || !Array.isArray(response.diagnostics)) {
        throw new Error('Invalid job timeline')
      }
      data.value = response
      loadError.value = false
    } catch {
      if (signal?.aborted || request !== latestRequest) return
      loadError.value = true
    } finally {
      if (request === latestRequest) loading.value = false
    }
  }

  function reset(): void {
    latestRequest += 1
    data.value = null
    loading.value = false
    loadError.value = false
  }

  return { data, loading, loadError, load, reset }
}
