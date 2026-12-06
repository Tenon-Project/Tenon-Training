import { ref } from 'vue'
import { trainingApiErrorStatus, type useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { parsePipelineDetail } from './pipelineParsers.ts'
import { sameUuid } from '../utils/uuid.ts'
import type { PipelineDetail } from '../types/pipeline.ts'

export function usePipelineEditorResource(apiCall: ReturnType<typeof useTrainingApi>['apiCall'], getId: () => string) {
  const pipeline = ref<PipelineDetail | null>(null)
  const error = ref<'forbidden' | 'notFound' | 'failed' | null>(null)
  const pending = ref(false)
  let serial = 0
  let controller: AbortController | null = null
  let timeout: ReturnType<typeof setTimeout> | null = null
  let activeId = ''
  function clear(): void {
    serial++
    controller?.abort(); controller = null
    if (timeout !== null) clearTimeout(timeout)
    timeout = null; pending.value = false; pipeline.value = null; error.value = null
  }
  async function load(): Promise<PipelineDetail | null> {
    const id = getId()
    if (pending.value && sameUuid(activeId, id)) return null
    clear()
    activeId = id
    const version = serial
    const requestController = new AbortController()
    controller = requestController
    timeout = setTimeout(() => requestController.abort(), 15_000)
    pending.value = true
    const current = () => version === serial && sameUuid(getId(), id)
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.detail(id), { signal: requestController.signal, timeout: 15_000 }), { silent: true })
      if (!current()) return null
      const parsed = parsePipelineDetail(response)
      if (!sameUuid(parsed.pipeline_id, id)) throw new Error('pipeline-scope-mismatch')
      pipeline.value = parsed
      return parsed
    } catch (reason: unknown) {
      if (current()) {
        const status = trainingApiErrorStatus(reason)
        error.value = status === 403 ? 'forbidden' : status === 404 ? 'notFound' : 'failed'
      }
      return null
    } finally {
      if (version === serial) {
        if (timeout !== null) clearTimeout(timeout)
        timeout = null; controller = null; pending.value = false
      }
    }
  }
  return { pipeline, error, pending, load, clear }
}
