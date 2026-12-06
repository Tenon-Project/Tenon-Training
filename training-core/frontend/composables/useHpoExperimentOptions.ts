import { onBeforeUnmount, ref, type Ref } from 'vue'
import type { HpoExperimentOption } from '../types/hpo.ts'
import { canonicalUuid, sameUuid } from '../utils/uuid.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

function record(value: unknown): value is Record<string, unknown> { return typeof value === 'object' && value !== null && !Array.isArray(value) }
export function useHpoExperimentOptions(projectId: Ref<string>) {
  const { apiCall } = useTrainingApi()
  const { t } = useTrainingI18n()
  const options = ref<HpoExperimentOption[]>([])
  const loading = ref(false)
  const error = ref('')
  let serial = 0
  let controller: AbortController | null = null
  let pending: Promise<void> | null = null
  let pendingProject = ''
  let disposed = false
  function reset(): void {
    serial += 1; controller?.abort(); controller = null; pending = null; pendingProject = ''
    options.value = []; error.value = ''; loading.value = false
  }
  function load(): Promise<void> {
    if (disposed) return Promise.resolve()
    const project = projectId.value
    if (pending && project === pendingProject) return pending
    controller?.abort()
    const request = new AbortController()
    controller = request
    pendingProject = project
    const requestSerial = ++serial
    loading.value = true
    error.value = ''
    const current = () => !disposed && !request.signal.aborted && serial === requestSerial && projectId.value === project
    const promise = (async () => {
      try {
        const result: HpoExperimentOption[] = []
        const ids = new Set<string>()
        let pages = -1
        for (let page = 1; page <= 50; page++) {
          const value = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.projects.experiments(project, { page, pageSize: 200 }), { signal: request.signal }), { silent: true })
          if (!current()) return
          if (!record(value) || !Array.isArray(value.list) || !Number.isInteger(value.maxPage) || typeof value.maxPage !== 'number' || value.maxPage < 0 || value.maxPage > 50 || value.currentPage !== page) throw new Error('Experiment page unavailable')
          if (pages === -1) pages = value.maxPage
          if (pages !== value.maxPage || value.list.length > 200 || (page < pages && value.list.length !== 200)
            || (pages > 0 && !value.list.length) || (pages === 0 && value.list.length)) throw new Error('Experiment page incomplete')
          for (const item of value.list) {
            if (!record(item) || typeof item.id !== 'string' || !item.id || typeof item.name !== 'string' || !item.name
              || typeof item.project_id !== 'string' || !sameUuid(item.project_id, project)) throw new Error('Experiment scope unavailable')
            const id = canonicalUuid(item.id)
            if (ids.has(id)) throw new Error('Duplicate experiment')
            ids.add(id); result.push({ id: item.id, name: item.name })
          }
          if (page >= pages) { options.value = result; return }
        }
        throw new Error('Experiment catalog exceeds limit')
      } catch {
        if (!current()) return
        options.value = []
        error.value = t('training_core.hpo.errors.experimentsLoadFailed', '实验列表加载失败，请重试')
      } finally {
        if (current()) { loading.value = false; controller = null; pending = null }
      }
    })()
    pending = promise
    return promise
  }
  onBeforeUnmount(() => { disposed = true; reset() })
  return { options, loading, error, load, reset }
}
