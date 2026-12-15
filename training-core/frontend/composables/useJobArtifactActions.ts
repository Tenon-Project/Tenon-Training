import { computed, onUnmounted, ref, watch, type ComputedRef, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { trainingApiErrorCode, useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { parseJobArtifactDeletion, parseJobArtifactDownload, parseJobCheckpointMark, type JobArtifactScope } from './jobArtifactParsers.ts'
import { sameUuid } from '../utils/uuid.ts'

interface ArtifactReference {
  id: string
  name?: string | null
}

interface CheckpointReference {
  id: string
  artifact?: ArtifactReference | null
}

export interface JobArtifactActions {
  downloadingArtifactId: Ref<string>
  deletingArtifactId: Ref<string>
  markingCheckpointId: Ref<string>
  busy: ComputedRef<boolean>
  onDeleteArtifact: (id: string) => Promise<void>
  onDownloadArtifact: (id: string) => Promise<void>
  onMarkCheckpoint: (id: string, kind: 'latest' | 'best') => Promise<void>
}

export function useJobArtifactActions(options: {
  jobId: Readonly<Ref<string>>
  projectId: Readonly<Ref<string>>
  artifacts: Readonly<Ref<ArtifactReference[]>>
  checkpoints: Readonly<Ref<CheckpointReference[]>>
  canRead: Readonly<Ref<boolean>>
  canWrite: Readonly<Ref<boolean>>
  canDelete: Readonly<Ref<boolean>>
  reload: () => Promise<void>
}): JobArtifactActions {
  const { apiCall, confirm, showSuccess, showError } = useTrainingApi()
  const { t } = useTrainingI18n()
  const downloadingArtifactId = ref('')
  const deletingArtifactId = ref('')
  const markingCheckpointId = ref('')
  const busy = computed(() => Boolean(downloadingArtifactId.value || deletingArtifactId.value || markingCheckpointId.value))
  let generation = 0
  let destroyed = false

  function context(id: string): { scope: JobArtifactScope; current: () => boolean } {
    const scope = { id, jobId: options.jobId.value, projectId: options.projectId.value }
    const requestGeneration = generation
    return {
      scope,
      current: () => !destroyed && generation === requestGeneration
        && sameUuid(scope.jobId, options.jobId.value) && sameUuid(scope.projectId, options.projectId.value),
    }
  }

  function artifactExists(id: string): boolean {
    return options.artifacts.value.some(item => sameUuid(item.id, id))
      || options.checkpoints.value.some(item => item.artifact && sameUuid(item.artifact.id, id))
  }

  async function onDeleteArtifact(id: string): Promise<void> {
    const item = options.artifacts.value.find(artifact => sameUuid(artifact.id, id))
    if (destroyed || busy.value || !options.canDelete.value || !item) return
    const { scope, current } = context(id)
    if (!current()) return
    deletingArtifactId.value = id
    try {
      if (!await confirm(t('training_core.common.confirmAction'),
        t('training_core.jobDetail.confirm.deleteArtifact', { name: item.name || t('training_core.jobDetail.tabs.artifacts') }), 'error')) return
      if (!current() || !options.canDelete.value || !options.artifacts.value.some(artifact => sameUuid(artifact.id, id))) return
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.artifacts.delete(id), {}), { silent: true })
      if (!current() || !options.canDelete.value) return
      parseJobArtifactDeletion(response, scope)
      showSuccess(t('training_core.jobDetail.messages.artifactDeleted'))
      await options.reload()
    } catch {
      if (current() && options.canDelete.value) showError(t('training_core.jobDetail.messages.artifactDeleteFailed'))
    } finally {
      if (current()) deletingArtifactId.value = ''
    }
  }

  async function onDownloadArtifact(id: string): Promise<void> {
    if (destroyed || busy.value || !options.canRead.value || !artifactExists(id)) return
    const { scope, current } = context(id)
    if (!current()) return
    downloadingArtifactId.value = id
    try {
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.artifacts.downloadUrl(id), { expires_seconds: 600 }), { silent: true })
      if (!current() || !options.canRead.value || !artifactExists(id)) return
      window.open(parseJobArtifactDownload(response, scope), '_blank', 'noopener,noreferrer')
    } catch (error: unknown) {
      if (current() && options.canRead.value) showError(trainingApiErrorCode(error) === 'training.artifact.object_missing'
        ? t('training_core.jobDetail.messages.artifactMissing', '存储对象缺失，请重新上传或重新生成产物')
        : t('training_core.jobDetail.messages.artifactDownloadFailed'))
    } finally {
      if (current()) downloadingArtifactId.value = ''
    }
  }

  async function onMarkCheckpoint(id: string, kind: 'latest' | 'best'): Promise<void> {
    const exists = () => options.checkpoints.value.some(item => sameUuid(item.id, id))
    if (destroyed || busy.value || !options.canWrite.value || !exists()) return
    const { scope, current } = context(id)
    if (!current()) return
    markingCheckpointId.value = id
    try {
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.checkpoints.mark(id, kind), {}), { silent: true })
      if (!current() || !options.canWrite.value || !exists()) return
      parseJobCheckpointMark(response, scope, kind)
      showSuccess(t(`training_core.jobDetail.messages.${kind === 'latest' ? 'markedLatest' : 'markedBest'}`))
      await options.reload()
    } catch {
      if (current() && options.canWrite.value) showError(t('training_core.jobDetail.messages.checkpointMarkFailed'))
    } finally {
      if (current()) markingCheckpointId.value = ''
    }
  }

  function reset(): void {
    generation += 1
    downloadingArtifactId.value = ''
    deletingArtifactId.value = ''
    markingCheckpointId.value = ''
  }

  watch([options.jobId, options.projectId, options.canRead, options.canWrite, options.canDelete], reset, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { downloadingArtifactId, deletingArtifactId, markingCheckpointId, busy, onDeleteArtifact, onDownloadArtifact, onMarkCheckpoint }
}
