import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'

interface DeleteResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
  reason?: string
  workspace_reclamation?: boolean
}

export function useDeleteApproval(onStatus?: (state: 'expired' | 'pending_approval_unavailable' | 'failed' | 'reclaiming', reason?: string) => void) {
  const { showWarning, showError, confirmPendingApproval, apiCall } = useTrainingApi()
  const { t } = useTrainingI18n()
  const tokens = new Map<string, string>()

  function payload(key: string) {
    const token = tokens.get(key)
    return token ? { approval_token: token } : {}
  }

  async function pollReclamation(key: string, approvalId: string, isCurrent: () => boolean, waitForApproval: () => boolean = () => false): Promise<boolean> {
    for (let attempt = 0; attempt < 120 && isCurrent(); attempt++) {
      let result: DeleteResult | null = null
      try {
        result = await apiCall<DeleteResult>(
          c => c.get<DeleteResult>(trainingEndpoints.projects.deleteStatus(key, approvalId)), { silent: true },
        )
      } catch {
        // The approved intent is durable. A transient read failure is not a denial.
      }
      if (!isCurrent()) return false
      if (result?.deleted === true) {
        tokens.delete(key)
        return true
      }
      if (result?.state === 'failed') {
        tokens.set(key, 'retry-delete:' + approvalId)
        onStatus?.('failed', result.reason)
        showError(result.reason || t('training_core.projectDelete.result.failedDescription', '项目未能安全删除'))
        return false
      }
      if (result?.state === 'pending_approval' && !waitForApproval()) {
        // Multi-person requests are not treated as approved.
        return false
      }
      if (result?.state === 'reclaiming') onStatus?.('reclaiming')
      await new Promise(resolve => setTimeout(resolve, 2000))
    }
    return false
  }

  async function completed(key: string, result: DeleteResult | null, isCurrent: () => boolean = () => true) {
    if (!isCurrent()) return false
    if (result?.deleted === true) {
      tokens.delete(key)
      return true
    }
    if (result?.state === 'reclaiming' && result.approval_id && onStatus) {
      onStatus('reclaiming')
      return pollReclamation(key, String(result.approval_id), isCurrent)
    }
    if (result?.state === 'expired' && result.approval_id) {
      tokens.set(key, 'retry-delete:' + result.approval_id)
      showWarning(t('training_core.projectDelete.result.expiredDescription', '确认已失效，请重新提交删除申请。'))
    } else if (result?.state === 'failed' && onStatus) {
      if (result.approval_id) tokens.set(key, 'retry-delete:' + result.approval_id)
      onStatus('failed', result.reason)
      showError(result.reason || t('training_core.projectDelete.result.failedDescription', '项目未能安全删除'))
    } else if (result?.state === 'denied' && onStatus) {
      if (result.approval_id) tokens.set(key, 'retry-delete:' + result.approval_id)
      showWarning(result.reason || t('training_core.projectDelete.states.denied', '审批已拒绝'))
    } else if (result?.state === 'pending_approval_unavailable') {
      showWarning(t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用'))
    } else if (result?.state === 'pending_approval') {
      if (result.approval_id && confirmPendingApproval) {
        let failureReason = ''
        const id = String(result.approval_id)
        const confirmation = onStatus
          ? confirmPendingApproval(id, reason => { if (isCurrent()) failureReason = reason })
          : confirmPendingApproval(id)
        let active = true
        let awaitingConfirmation = true
        const progress = onStatus ? pollReclamation(key, id, () => active && isCurrent(), () => awaitingConfirmation) : null
        const first = progress
          ? await Promise.race([confirmation.then(outcome => ({ outcome })), progress.then(done => ({ done }))])
          : { outcome: await confirmation }
        if ('done' in first) {
          active = false
          return first.done
        }
        awaitingConfirmation = false
        const outcome = first.outcome
        if (!isCurrent()) { active = false; return false }
        if (outcome === 'succeeded') {
          active = false
          tokens.delete(key)
          return true
        }
        if (outcome === 'cancelled') {
          active = false
          tokens.set(key, 'retry-delete:' + result.approval_id)
          onStatus?.('expired')
          return false
        }
        if (outcome === 'unavailable') {
          active = false
          onStatus?.('pending_approval_unavailable')
          showWarning(t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用'))
          return false
        }
        if (outcome === 'failed') {
          if (progress) return progress
          tokens.set(key, 'retry-delete:' + result.approval_id)
          onStatus?.('failed', failureReason)
          showError(failureReason || t('training_core.datasetList.messages.deleteFailed', '提交删除请求失败，请重试'))
          return false
        }
        if (outcome === 'pending' && progress) return progress
        active = false
      }
      showWarning(t('training_core.jobStates.pendingApproval', '等待审批'))
    } else {
      showError(t('training_core.datasetList.messages.deleteFailed', '提交删除请求失败，请重试'))
    }
    return false
  }

  return { payload, completed }
}
