import { ref } from 'vue'
import type { useTrainingApi } from './useTrainingApi.ts'
import type { HpoStudy, HpoTrial } from '../types/hpo.ts'
import { parseHpoStudy, parseHpoTrials } from './hpoParsers.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { sameUuid } from '../utils/uuid.ts'

export function useHpoStudyDetails(
  apiCall: ReturnType<typeof useTrainingApi>['apiCall'],
  getScope: () => HpoStudy | null,
  messages: { detail: () => string; trials: () => string },
) {
  const selectedStudy = ref<HpoStudy | null>(null)
  const trials = ref<HpoTrial[]>([])
  const detailLoading = ref(false), trialsLoading = ref(false)
  const detailError = ref(''), trialsError = ref('')
  let generation = 0
  let detailController: AbortController | null = null
  let trialsController: AbortController | null = null
  let pendingDetail: Promise<void> | null = null
  let pendingTrials: Promise<void> | null = null
  const current = (scope: HpoStudy, version: number) => {
    const active = getScope()
    return generation === version && Boolean(active && sameUuid(active.id, scope.id) && sameUuid(active.project_id, scope.project_id))
  }
  function clear(): void {
    generation++
    detailController?.abort(); trialsController?.abort()
    detailController = null; trialsController = null
    pendingDetail = null; pendingTrials = null
    selectedStudy.value = null; trials.value = []
    detailLoading.value = false; trialsLoading.value = false
    detailError.value = ''; trialsError.value = ''
  }
  function loadTrials(): Promise<void> {
    const scope = getScope()
    if (!scope || detailError.value) return Promise.resolve()
    if (pendingTrials) return pendingTrials
    const version = generation
    const controller = new AbortController()
    trialsController = controller
    trialsLoading.value = true; trialsError.value = ''
    const promise = (async () => {
      try {
        const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.hpo.trials(scope.project_id, scope.id), { signal: controller.signal, timeout: 15_000 }), { silent: true })
        if (!current(scope, version) || controller.signal.aborted) return
        const next = parseHpoTrials(response)
        const ids = new Set<string>()
        for (const row of next) {
          const id = row.id.replaceAll('-', '').toLowerCase()
          if (!sameUuid(row.project_id, scope.project_id) || !sameUuid(row.study_id, scope.id) || ids.has(id)) throw new Error('hpo-trial-scope-mismatch')
          ids.add(id)
        }
        trials.value = next
      } catch {
        if (current(scope, version) && !controller.signal.aborted) { trials.value = []; trialsError.value = messages.trials() }
      } finally {
        if (current(scope, version)) { trialsLoading.value = false; trialsController = null; pendingTrials = null }
      }
    })()
    pendingTrials = promise
    return promise
  }
  function load(item: HpoStudy): Promise<void> {
    const active = getScope()
    if (!active || !sameUuid(item.id, active.id) || !sameUuid(item.project_id, active.project_id)) return Promise.resolve()
    if (pendingDetail && selectedStudy.value && sameUuid(selectedStudy.value.id, item.id) && sameUuid(selectedStudy.value.project_id, item.project_id)) return pendingDetail
    clear()
    const version = generation
    const controller = new AbortController()
    detailController = controller
    selectedStudy.value = item; detailLoading.value = true
    const promise = (async () => {
      try {
        const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.hpo.detail(item.project_id, item.id), { signal: controller.signal, timeout: 15_000 }), { silent: true })
        if (!current(item, version) || controller.signal.aborted) return
        const next = parseHpoStudy(response)
        if (!sameUuid(next.project_id, item.project_id) || !sameUuid(next.id, item.id)) throw new Error('hpo-detail-scope-mismatch')
        selectedStudy.value = next
        await loadTrials()
      } catch {
        if (current(item, version) && !controller.signal.aborted) detailError.value = messages.detail()
      } finally {
        if (current(item, version)) { detailLoading.value = false; detailController = null; pendingDetail = null }
      }
    })()
    pendingDetail = promise
    return promise
  }
  return { selectedStudy, trials, detailLoading, trialsLoading, detailError, trialsError, load, loadTrials, clear }
}
