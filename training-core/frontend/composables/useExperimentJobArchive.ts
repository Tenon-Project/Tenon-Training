import { onUnmounted, ref, watch, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { sameUuid } from '../utils/uuid.ts'

export interface ExperimentArchiveJob {
  id: string
  project_id: string
  experiment_id: string
  state: string
  can_archive?: boolean
}

const terminal = new Set(['completed', 'failed', 'cancelled', 'preempted'])

export function useExperimentJobArchive(options: {
  experimentId: Readonly<Ref<string>>
  projectId: Readonly<Ref<string>>
  jobs: Readonly<Ref<ExperimentArchiveJob[]>>
  canSubmit: Readonly<Ref<boolean>>
  loading: Readonly<Ref<boolean>>
  generation: () => number
  reload: () => Promise<void>
}) {
  const { apiCall, showSuccess, showError } = useTrainingApi()
  const { t } = useTrainingI18n()
  const archiveDialog = ref(false)
  const archiving = ref(false)
  let targetId = ''
  let targetGeneration = 0
  let destroyed = false

  function eligible(item: ExperimentArchiveJob): boolean {
    return !destroyed && !options.loading.value && options.canSubmit.value && item.can_archive === true
      && sameUuid(item.project_id, options.projectId.value) && sameUuid(item.experiment_id, options.experimentId.value)
      && terminal.has(item.state) && options.jobs.value.some(job => sameUuid(job.id, item.id) && job === item)
  }
  function requestArchive(item: ExperimentArchiveJob): void {
    if (archiving.value || archiveDialog.value || !eligible(item)) return
    targetId = item.id
    targetGeneration = options.generation()
    archiveDialog.value = true
  }
  async function archiveSelectedJob(): Promise<void> {
    if (archiving.value || !archiveDialog.value) return
    if (targetGeneration !== options.generation()) { archiveDialog.value = false; targetId = ''; return }
    const item = options.jobs.value.find(job => sameUuid(job.id, targetId))
    if (!item || !eligible(item)) { archiveDialog.value = false; targetId = ''; return }
    const generation = targetGeneration, experiment = options.experimentId.value, project = options.projectId.value
    const current = () => !destroyed && options.canSubmit.value && generation === options.generation()
      && sameUuid(experiment, options.experimentId.value) && sameUuid(project, options.projectId.value)
    archiving.value = true
    try {
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.jobs.archive(item.id), {}), { silent: true })
      if (!current()) return
      if (typeof response !== 'object' || response === null || !('id' in response) || typeof response.id !== 'string'
        || !sameUuid(response.id, item.id) || !('project_id' in response) || typeof response.project_id !== 'string' || !sameUuid(response.project_id, project)
        || !('experiment_id' in response) || typeof response.experiment_id !== 'string' || !sameUuid(response.experiment_id, experiment)
        || !('archived_at' in response) || typeof response.archived_at !== 'string' || !response.archived_at) throw new Error('Invalid archive response')
      archiveDialog.value = false
      targetId = ''
      showSuccess(t('training_core.experimentDetail.jobs.messages.archived', '任务已从实验默认列表移除'))
      await options.reload()
    } catch {
      if (current()) showError(t('training_core.experimentDetail.errors.actionFailed', '操作失败，请稍后重试'))
    } finally {
      archiving.value = false
    }
  }
  watch([options.experimentId, options.projectId, options.canSubmit], () => { archiveDialog.value = false; targetId = '' }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true })
  return { archiveDialog, archiving, requestArchive, archiveSelectedJob, canArchive: eligible }
}
