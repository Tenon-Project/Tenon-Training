import { useWorkspaceI18n } from './useWorkspaceI18n.ts'

const OPERATION_ERROR_KEYS: Record<string, string> = {
  workspace_worker_retry_exhausted: 'training_workspace.manager.result.errors.workerRetryExhausted',
  storage_accounting_failed: 'training_workspace.manager.result.errors.storageAccountingFailed',
}

/**
 * 将后端可审计错误码投影为用户可理解的本地化文案。
 * 原始错误消息可能包含插件名、运行时实现细节或内部状态，不能直接渲染到页面。
 */
export function useWorkspaceOperationError() {
  const { t } = useWorkspaceI18n()

  function operationErrorMessage(errorCode: string): string {
    const key = OPERATION_ERROR_KEYS[errorCode]
    if (key === OPERATION_ERROR_KEYS.workspace_worker_retry_exhausted) {
      return t(key, '运行时暂时不可用，操作未完成。请检查运行池后重试。')
    }
    if (key === OPERATION_ERROR_KEYS.storage_accounting_failed) {
      return t(key, '存储用量同步失败，操作未完成。请稍后重试。')
    }
    return t('training_workspace.manager.result.errors.generic', '操作未完成，请检查运行时状态后重试。')
  }

  return { operationErrorMessage }
}
