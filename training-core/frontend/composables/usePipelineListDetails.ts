import { ref } from 'vue'
import type { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { parsePipelineDetail, parsePipelineRuns } from './pipelineParsers.ts'
import type { PipelineDetail, PipelineRunSummary } from '../types/pipeline.ts'

interface PipelineScope { pipelineId: string; projectId: string }

export function usePipelineListDetails(
  apiCall: ReturnType<typeof useTrainingApi>['apiCall'],
  getScope: () => PipelineScope | null,
  messages: { detail: () => string; runs: () => string },
) {
  const detail = ref<PipelineDetail | null>(null)
  const runs = ref<PipelineRunSummary[]>([])
  const detailLoading = ref(false)
  const runsLoading = ref(false)
  const detailError = ref('')
  const runsError = ref('')
  let generation = 0
  let detailController: AbortController | null = null
  let runsController: AbortController | null = null
  function current(scope: PipelineScope, version: number): boolean {
    const active = getScope()
    return generation === version && active?.pipelineId === scope.pipelineId && active.projectId === scope.projectId
  }
  function clear(): void {
    generation++
    detailController?.abort(); runsController?.abort()
    detailController = null; runsController = null
    detail.value = null; runs.value = []
    detailLoading.value = false; runsLoading.value = false
    detailError.value = ''; runsError.value = ''
  }
  async function loadDetail(): Promise<void> {
    const scope = getScope()
    if (!scope || detailLoading.value) return
    const version = generation
    const controller = new AbortController()
    detailController = controller
    detailLoading.value = true; detailError.value = ''; detail.value = null
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.detail(scope.pipelineId), { signal: controller.signal, timeout: 15_000 }), { silent: true })
      if (!current(scope, version)) return
      const parsed = parsePipelineDetail(response)
      if (parsed.pipeline_id !== scope.pipelineId || parsed.project_id !== scope.projectId) throw new Error('pipeline-scope-mismatch')
      detail.value = parsed
    } catch {
      if (current(scope, version)) detailError.value = messages.detail()
    } finally {
      if (current(scope, version)) { detailLoading.value = false; detailController = null }
    }
  }
  async function loadRuns(): Promise<void> {
    const scope = getScope()
    if (!scope || runsLoading.value) return
    const version = generation
    const controller = new AbortController()
    runsController = controller
    runsLoading.value = true; runsError.value = ''; runs.value = []
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.runs(scope.projectId, { pipeline_id: scope.pipelineId, limit: 10 }), { signal: controller.signal, timeout: 15_000 }), { silent: true })
      if (!current(scope, version)) return
      const parsed = parsePipelineRuns(response)
      if (parsed.some(run => run.pipeline_id !== scope.pipelineId || run.project_id !== scope.projectId)) throw new Error('pipeline-runs-scope-mismatch')
      runs.value = parsed
    } catch {
      if (current(scope, version)) runsError.value = messages.runs()
    } finally {
      if (current(scope, version)) { runsLoading.value = false; runsController = null }
    }
  }
  return { detail, runs, detailLoading, runsLoading, detailError, runsError, loadDetail, loadRuns, clear }
}
