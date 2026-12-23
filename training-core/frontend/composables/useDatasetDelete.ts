import { onUnmounted, ref, type Ref } from 'vue'
import { useDeleteApproval } from './useDeleteApproval.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import type { DatasetListItem } from '../utils/datasetList.ts'

interface DeleteDatasetResponse {
  deleted?: boolean
  state?: string
  approval_id?: string
}

export function useDatasetDelete(options: {
  projectId: Readonly<Ref<string>>
  datasets: Readonly<Ref<DatasetListItem[]>>
  canWrite: Readonly<Ref<boolean>>
  readGeneration: () => number
  reload: () => Promise<void>
}) {
  const { apiCall, confirm, showSuccess, showError } = useTrainingApi()
  const approval = useDeleteApproval()
  const { t } = useTrainingI18n()
  const deletingDatasetId = ref('')
  let destroyed = false

  async function onDelete(item: DatasetListItem): Promise<void> {
    const exists = () => options.datasets.value.some(dataset => dataset.id === item.id && dataset.project_id === options.projectId.value)
    if (destroyed || !options.canWrite.value || deletingDatasetId.value || !exists()) return
    const scope = options.projectId.value
    const generation = options.readGeneration()
    const current = () => !destroyed && options.projectId.value === scope && options.readGeneration() === generation
    deletingDatasetId.value = item.id
    try {
      if (!await confirm(t('training_core.common.actions.confirm'),
        t('training_core.datasetList.confirm.delete', '删除数据集 "{name}" 需要审批，确认提交？', { name: item.name }))) return
      if (!current() || !options.canWrite.value || !exists()) return
      const response = await apiCall<DeleteDatasetResponse>(client => client.post(
        trainingEndpoints.datasets.delete(item.id), approval.payload(item.id),
      ), { silent: true })
      if (!current()) return
      if (!await approval.completed(item.id, response, current) || !current()) return
      showSuccess(t('training_core.datasetList.messages.deleted', '数据集已删除'))
      await options.reload()
    } catch {
      if (current()) showError(t('training_core.datasetList.messages.deleteFailed', '提交删除请求失败，请重试'))
    } finally {
      deletingDatasetId.value = ''
    }
  }

  onUnmounted(() => { destroyed = true })
  return { deletingDatasetId, onDelete }
}
