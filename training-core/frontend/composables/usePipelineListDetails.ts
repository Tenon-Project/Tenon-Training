import { ref } from 'vue'
import type { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { isPipelineContractError, parsePipelineDetail, parsePipelineRuns } from './pipelineParsers.ts'
import type { PipelineDetail, PipelineRunSummary } from '../types/pipeline.ts'

interface PipelineScope { pipelineId: string; projectId: string }

export function usePipelineListDetails(
  apiCall: ReturnType<typeof useTrainingApi>['apiCall'],
  getScope: () => PipelineScope | null,
  messages: { detail: () => string; runs: () => string; contractHint?: () => string },
) {
  const detail = ref<PipelineDetail | null>(null)
  const runs = ref<PipelineRunSummary[]>([])
  const detailLoading = ref(false)
  const runsLoading = ref(false)
  const detailError = ref('')
  const runsError = ref('')
  const detailErrorRetryable = ref(true)
  const runsErrorRetryable = ref(true)
  let generation = 0
  let detailController: AbortController | null = null
  let runsController: AbortController | null = null
  function formatContractMessage(reason: Error): string {
    const hint = messages.contractHint?.() || '请联系管理员检查训练插件前后端版本是否一致。'
    return `${reason.message}（${hint}）`
  }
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
    detailErrorRetryable.value = true; runsErrorRetryable.value = true
  }
  async function loadDetail(): Promise<void> {
    const scope = getScope()
    if (!scope || detailLoading.value) return
    const version = generation
    const controller = new AbortController()
    detailController = controller
    detailLoading.value = true; detailError.value = ''; detailErrorRetryable.value = true; detail.value = null
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.detail(scope.pipelineId), { signal: controller.signal, timeout: 15_000 }), { silent: true })
      if (!current(scope, version)) return
      const parsed = parsePipelineDetail(response)
      if (parsed.pipeline_id !== scope.pipelineId || parsed.project_id !== scope.projectId) throw new Error('pipeline-scope-mismatch')
      detail.value = parsed
    } catch (reason: unknown) {
      if (current(scope, version)) {
        if (isPipelineContractError(reason)) {
          detailError.value = formatContractMessage(reason)
          detailErrorRetryable.value = false
        } else {
          detailError.value = messages.detail()
          detailErrorRetryable.value = true
        }
      }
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
    runsLoading.value = true; runsError.value = ''; runsErrorRetryable.value = true; runs.value = []
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.runs(scope.projectId, { pipeline_id: scope.pipelineId, limit: 10 }), { signal: controller.signal, timeout: 15_000 }), { silent: true })
      if (!current(scope, version)) return
      const parsed = parsePipelineRuns(response)
      if (parsed.some(run => run.pipeline_id !== scope.pipelineId || run.project_id !== scope.projectId)) throw new Error('pipeline-runs-scope-mismatch')
      runs.value = parsed
    } catch (reason: unknown) {
      if (current(scope, version)) {
        if (isPipelineContractError(reason)) {
          runsError.value = formatContractMessage(reason)
          runsErrorRetryable.value = false
        } else {
          runsError.value = messages.runs()
          runsErrorRetryable.value = true
        }
      }
    } finally {
      if (current(scope, version)) { runsLoading.value = false; runsController = null }
    }
  }
  return {
    detail, runs, detailLoading, runsLoading, detailError, runsError,
    detailErrorRetryable, runsErrorRetryable, loadDetail, loadRuns, clear,
  }
}
