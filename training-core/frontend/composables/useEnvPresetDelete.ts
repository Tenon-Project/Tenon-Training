import { onUnmounted, ref, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useDeleteApproval } from './useDeleteApproval.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

interface PresetResource { id: string; project_id: string; name: string }
interface DeleteResponse { deleted?: boolean; state?: string; approval_id?: string }

export function useEnvPresetDelete(options: {
  projectId: Readonly<Ref<string>>
  presets: Readonly<Ref<PresetResource[]>>
  canDelete: Readonly<Ref<boolean>>
  loading: Readonly<Ref<boolean>>
  readGeneration: () => number
  reload: (id: string) => Promise<void>
}) {
  const { apiCall, confirm, showSuccess, showError } = useTrainingApi()
  const approval = useDeleteApproval()
  const { t } = useTrainingI18n()
  const deletingPresetId = ref('')
  let destroyed = false

  async function onDeletePreset(item: PresetResource): Promise<void> {
    const exists = () => options.presets.value.some(preset => preset.id === item.id && preset.project_id === options.projectId.value)
    if (destroyed || !options.canDelete.value || options.loading.value || deletingPresetId.value || !exists()) return
    const project = options.projectId.value
    const generation = options.readGeneration()
    const current = () => !destroyed && project === options.projectId.value && generation === options.readGeneration()
    deletingPresetId.value = item.id
    try {
      if (!await confirm(t('training_core.common.confirmAction', '确认操作'),
        t('training_core.envPresetList.confirm.delete', '删除环境预设 "{name}" 需要审批，确认提交？', { name: item.name }))) return
      if (!current() || !exists() || !options.canDelete.value || options.loading.value) return
      const response = await apiCall<DeleteResponse>(client => client.post(trainingEndpoints.envPresets.delete(item.id), approval.payload(item.id)), { silent: true })
      if (!current()) return
      if (!await approval.completed(item.id, response, current) || !current()) return
      showSuccess(t('training_core.envPresetList.messages.deleted', '环境预设已删除'))
      await options.reload(item.id)
    } catch {
      if (current()) showError(t('training_core.envPresetList.messages.deleteFailed', '提交删除请求失败，请重试'))
    } finally {
      deletingPresetId.value = ''
    }
  }

  onUnmounted(() => { destroyed = true })
  return { deletingPresetId, onDeletePreset }
}
