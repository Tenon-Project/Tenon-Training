import { onUnmounted, ref, shallowRef, watch, type Ref } from 'vue'
import { canonicalUuid } from '../utils/uuid.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

export function useExperimentAnalysis<T extends { selected_job_ids?: string[] }>(options: {
  experimentId: Readonly<Ref<string>>; canReadJobs: Readonly<Ref<boolean>>; canReadTracking: Readonly<Ref<boolean>>
  selectedIds: Readonly<Ref<string[]>>; metricFilter: Readonly<Ref<string>>; ready: Readonly<Ref<boolean>>; generation: () => number
}) {
  const { apiCall } = useTrainingApi(), { t } = useTrainingI18n()
  const analysis = shallowRef<T | null>(null), analysisLoading = ref(false), analysisError = ref('')
  let controller: AbortController | null = null, serial = 0, destroyed = false
  function resetAnalysis(): void {
    serial++; controller?.abort(); analysis.value = null; analysisLoading.value = false; analysisError.value = ''
  }
  async function loadAnalysis(): Promise<void> {
    if (destroyed || analysisLoading.value || !options.ready.value || !options.canReadJobs.value || !options.canReadTracking.value
      || !options.experimentId.value || !options.selectedIds.value.length || options.selectedIds.value.length > 12) return
    controller?.abort()
    const abort = new AbortController(); controller = abort
    const request = ++serial, generation = options.generation(), experiment = options.experimentId.value
    const selected = [...options.selectedIds.value], filter = options.metricFilter.value
    const current = () => !destroyed && request === serial && generation === options.generation() && experiment === options.experimentId.value
      && options.canReadJobs.value && options.canReadTracking.value && options.ready.value
    analysis.value = null; analysisError.value = ''; analysisLoading.value = true
    try {
      const result = await apiCall<T>(client => client.post(trainingEndpoints.experiments.analysis(experiment), {
        job_ids: selected, metric_names: filter.split(',').map(item => item.trim()).filter(Boolean), max_points_per_series: 200,
      }, { signal: abort.signal }), { silent: true })
      if (!current()) return
      const expected = new Set(selected.map(canonicalUuid))
      if (!result || !Array.isArray(result.selected_job_ids) || result.selected_job_ids.length !== expected.size
        || result.selected_job_ids.some(id => typeof id !== 'string' || !expected.has(canonicalUuid(id)))
        || new Set(result.selected_job_ids.map(canonicalUuid)).size !== expected.size) throw new Error('Invalid experiment analysis scope')
      analysis.value = result
    } catch {
      if (current()) analysisError.value = t('training_core.experimentDetail.analysis.loadFailed', '实验分析加载失败，请重试')
    } finally { if (current()) analysisLoading.value = false }
  }
  watch([options.experimentId, options.canReadJobs, options.canReadTracking, options.selectedIds], resetAnalysis, { flush: 'sync' })
  watch(options.ready, value => { if (!value) resetAnalysis() }, { flush: 'sync' })
  watch(options.metricFilter, () => {
    const reload = Boolean(analysis.value)
    resetAnalysis()
    if (reload) void loadAnalysis()
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; resetAnalysis() })
  return { analysis, analysisLoading, analysisError, loadAnalysis, resetAnalysis }
}
