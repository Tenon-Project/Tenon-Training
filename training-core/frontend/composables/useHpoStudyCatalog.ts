import { onBeforeUnmount, ref, type Ref } from 'vue'
import type { HpoStudy } from '../types/hpo.ts'
import { sameUuid, canonicalUuid } from '../utils/uuid.ts'
import { parseHpoStudies } from './hpoParsers.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

export function useHpoStudyCatalog(projectId: Ref<string>) {
  const { apiCall } = useTrainingApi()
  const { t } = useTrainingI18n()
  const items = ref<HpoStudy[]>([])
  const loading = ref(false)
  const error = ref('')
  let serial = 0
  let controller: AbortController | null = null
  let pending: Promise<boolean> | null = null
  let pendingProject = ''
  let disposed = false

  function reset(): void {
    serial += 1
    controller?.abort()
    controller = null
    pending = null
    pendingProject = ''
    loading.value = false
    error.value = ''
    items.value = []
  }

  function load(force = false): Promise<boolean> {
    if (disposed) return Promise.resolve(false)
    const project = projectId.value
    if (!force && pending && project === pendingProject) return pending
    controller?.abort()
    const request = new AbortController()
    controller = request
    const requestSerial = ++serial
    pendingProject = project
    loading.value = true
    error.value = ''
    const current = () => !disposed && !request.signal.aborted && requestSerial === serial && project === projectId.value
    const promise = (async () => {
      try {
        const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.hpo.list(project), { signal: request.signal }), { silent: true })
        if (!current()) return false
        const next = parseHpoStudies(response)
        const ids = new Set<string>()
        for (const item of next) {
          const id = canonicalUuid(item.id)
          if (!sameUuid(item.project_id, project) || ids.has(id)
            || !['draft', 'pending_approval', 'running', 'paused', 'completed', 'failed', 'cancelled', 'budget_exhausted'].includes(item.state)
            || !['random', 'grid', 'asha'].includes(item.strategy)
            || !['minimize', 'maximize'].includes(item.direction)) throw new Error('HPO catalog unavailable')
          ids.add(id)
        }
        items.value = next
        return true
      } catch {
        if (!current()) return false
        items.value = []
        error.value = t('training_core.hpo.errors.loadFailed', '无法加载 HPO Study，请重试')
        return false
      } finally {
        if (current()) { loading.value = false; controller = null; pending = null }
      }
    })()
    pending = promise
    return promise
  }
  onBeforeUnmount(() => { disposed = true; reset() })
  return { items, loading, error, load, reset }
}
