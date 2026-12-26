import { onUnmounted, ref, watch, type Ref } from 'vue'
import type { TrainingExperimentDetailItem, TrainingJobListItem, TrainingProjectSummary } from '../types/experimentDetail.ts'
import { canonicalUuid } from '../utils/uuid.ts'
import { parseExperimentDetail, parseExperimentJobPage, parseExperimentProject } from './experimentDetailParsers.ts'
import { trainingApiErrorStatus, useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'

export function useExperimentCatalog(options: {
  experimentId: Readonly<Ref<string>>; canReadJobs: Readonly<Ref<boolean>>
  selectedJobIds: Ref<string[]>; onReset: () => void; onLoaded: () => Promise<void>
}) {
  const { apiCall } = useTrainingApi(), { t } = useTrainingI18n()
  const exp = ref<TrainingExperimentDetailItem | null>(null), project = ref<TrainingProjectSummary | null>(null), jobs = ref<TrainingJobListItem[]>([])
  const loading = ref(false), loadError = ref('')
  let serial = 0, destroyed = false, controller: AbortController | null = null
  function reset(): void {
    serial++; controller?.abort(); exp.value = null; project.value = null; jobs.value = []; loading.value = false; loadError.value = ''; options.onReset()
  }
  async function load(background = false): Promise<void> {
    const id = options.experimentId.value
    if (!id || destroyed) return
    if (background) {
      serial++
      controller?.abort()
    } else {
      reset()
      loading.value = true
    }
    const request = serial, abort = new AbortController(); controller = abort
    const readable = options.canReadJobs.value
    const current = () => !destroyed && request === serial && id === options.experimentId.value && readable === options.canReadJobs.value
    try {
      const detail = parseExperimentDetail(await apiCall<unknown>(c => c.get(trainingEndpoints.experiments.detail(id), { signal: abort.signal }), { silent: true }), id)
      if (!current()) return
      const projectRequest = apiCall<unknown>(c => c.get(trainingEndpoints.projects.detail(detail.project_id), { signal: abort.signal }), { silent: true }).catch(() => null)
      const jobsRequest = readable ? readJobs(id, detail.project_id, abort.signal, current) : Promise.resolve([])
      const [metadata, collection] = await Promise.all([projectRequest, jobsRequest])
      if (!current()) return
      project.value = metadata ? parseExperimentProject(metadata, detail.project_id) : null
      exp.value = detail; jobs.value = collection
      const known = new Set(collection.map(item => item.id))
      options.selectedJobIds.value = options.selectedJobIds.value.filter(itemId => known.has(itemId))
      if (!background) loading.value = false
      void options.onLoaded()
    } catch (error) {
      if (!current() || background) return
      exp.value = null; project.value = null; jobs.value = []
      const status = trainingApiErrorStatus(error)
      loadError.value = status === 403 ? t('training_core.experimentDetail.errors.forbidden', '当前账号无权访问此实验')
        : status === 404 ? t('training_core.experimentDetail.errors.notFound', '实验不存在或已被删除')
          : status !== null && status >= 500 ? t('training_core.experimentDetail.errors.serviceUnavailable', '训练服务暂时不可用，请稍后重试')
            : t('training_core.experimentDetail.errors.loadFailed', '实验加载失败，请重试')
    } finally { if (current() && !background) loading.value = false }
  }
  async function readJobs(id: string, projectId: string, signal: AbortSignal, current: () => boolean): Promise<TrainingJobListItem[]> {
    const result: TrainingJobListItem[] = [], ids = new Set<string>()
    let pages = 1
    for (let page = 1; page <= pages; page++) {
      const payload = await apiCall<unknown>(c => c.get(trainingEndpoints.jobs.list({ experiment_id: id, page, pageSize: 200 }), { signal }), { silent: true })
      if (!current()) return []
      const parsed = parseExperimentJobPage(payload, id, projectId, page)
      if (page === 1) pages = parsed.maxPage
      else if (parsed.maxPage !== pages) throw new Error('Experiment pagination changed')
      for (const job of parsed.list) {
        const key = canonicalUuid(job.id)
        if (ids.has(key)) throw new Error('Duplicate experiment job')
        ids.add(key); result.push(job)
      }
    }
    return result
  }
  watch(options.experimentId, reset, { flush: 'sync' })
  watch(options.canReadJobs, () => { void load() }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { exp, project, jobs, loading, loadError, load, readGeneration: () => serial }
}
