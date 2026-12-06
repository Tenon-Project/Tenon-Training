import { useWorkspaceI18n } from './useWorkspaceI18n.ts'

export function useWorkspaceOperationPresentation() {
  const { t } = useWorkspaceI18n()
  function operationKindLabel(kind: string) {
    const fallback = ({
      create: '创建',
      start: '启动',
      stop: '停止',
      delete: '回收',
      resize: '调整存储',
      policy_update: '调整策略',
      submit_training: '提交训练',
    } as Record<string, string>)[kind]
    return fallback
      ? t(`training_workspace.manager.operationKinds.${kind}`, fallback)
      : t('training_workspace.manager.operationKinds.unknown', '其他操作')
  }
  function operationStateLabel(state: string) {
    const fallback = ({ pending: '等待执行', running: '执行中', succeeded: '成功', failed: '失败', cancelled: '已取消' } as Record<string, string>)[state]
    return fallback
      ? t(`training_workspace.manager.operationStates.${state}`, fallback)
      : t('training_workspace.manager.operationStates.unknown', '未知状态')
  }
  function operationStateColor(state: string) {
    if (state === 'succeeded') return 'success'
    if (state === 'failed' || state === 'cancelled') return 'error'
    if (state === 'running' || state === 'pending') return 'info'
    return 'default'
  }
  return { operationKindLabel, operationStateLabel, operationStateColor }
}
