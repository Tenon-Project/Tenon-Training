import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

interface DeleteResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
}

export function useDeleteApproval() {
  const { showWarning, showError, confirmPendingApproval } = useTrainingApi()
  const { t } = useTrainingI18n()
  const tokens = new Map<string, string>()

  function payload(key: string) {
    const token = tokens.get(key)
    return token ? { approval_token: token } : {}
  }

  async function completed(key: string, result: DeleteResult | null, isCurrent: () => boolean = () => true) {
    if (!isCurrent()) return false
    if (result?.deleted === true) {
      tokens.delete(key)
      return true
    }
    if (result?.state === 'expired' && result.approval_id) {
      tokens.set(key, 'retry-delete:' + result.approval_id)
      showWarning(t('training_core.projectDelete.result.expiredDescription', '确认已失效，请重新提交删除申请。'))
    } else if (result?.state === 'pending_approval_unavailable') {
      showWarning(t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用'))
    } else if (result?.state === 'pending_approval') {
      if (result.approval_id && confirmPendingApproval) {
        const outcome = await confirmPendingApproval(String(result.approval_id))
        if (!isCurrent()) return false
        if (outcome === 'succeeded') {
          tokens.delete(key)
          return true
        }
        if (outcome === 'cancelled') {
          tokens.set(key, 'retry-delete:' + result.approval_id)
          return false
        }
        if (outcome === 'unavailable') {
          showWarning(t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用'))
          return false
        }
        if (outcome === 'failed') {
          showError(t('training_core.datasetList.messages.deleteFailed', '提交删除请求失败，请重试'))
          return false
        }
      }
      showWarning(t('training_core.jobStates.pendingApproval', '等待审批'))
    } else {
      showError(t('training_core.datasetList.messages.deleteFailed', '提交删除请求失败，请重试'))
    }
    return false
  }

  return { payload, completed }
}
