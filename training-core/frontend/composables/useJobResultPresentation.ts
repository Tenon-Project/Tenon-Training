import { useTrainingI18n } from './useTrainingI18n.ts'

export function useJobResultPresentation() {
  const { t } = useTrainingI18n()
  function objectName(key: string | null | undefined): string {
    return key?.split('/').filter(Boolean).at(-1) || t('training_core.common.empty')
  }
  function formatBytes(value: number | string | null | undefined): string {
    if (value === null || value === undefined || typeof value === 'string' && !value.trim()) return t('training_core.common.empty')
    let size = Number(value)
    if (!Number.isFinite(size) || size < 0) return t('training_core.common.empty')
    const units = ['B', 'KB', 'MB', 'GB', 'TB']
    let index = 0
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index++ }
    return `${size.toFixed(index === 0 ? 0 : 1)} ${units[index]}`
  }
  function artifactTypeLabel(value: string): string {
    const key = ['checkpoint', 'model', 'metric', 'log', 'tensorboard', 'archive', 'other'].includes(value) ? value : 'unknown'
    return t(`training_core.jobDetail.artifacts.types.${key}`)
  }
  function artifactSourceLabel(value: string | null | undefined): string {
    const source = value || ''
    const key = ['runner', 'agent', 'user', 'system', 'sdk'].includes(source) ? source : 'unknown'
    return t(`training_core.jobDetail.artifacts.sources.${key}`)
  }
  function retentionPolicyLabel(value: string | null | undefined): string {
    const policy = value || ''
    const key = ['keep', 'latest_only', 'best_only', 'ttl', 'delete'].includes(policy) ? policy : 'unknown'
    return t(`training_core.jobDetail.checkpoints.policies.${key}`)
  }
  return { t, objectName, formatBytes, artifactTypeLabel, artifactSourceLabel, retentionPolicyLabel }
}
