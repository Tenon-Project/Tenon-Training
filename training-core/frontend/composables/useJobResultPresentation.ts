import { useTrainingI18n } from './useTrainingI18n.ts'
import type { JobCheckpointArtifactRef, JobCheckpointItem } from '../types/jobResults.ts'

export function useJobResultPresentation() {
  const { t } = useTrainingI18n()
  function objectName(key: string | null | undefined): string {
    return key?.split('/').filter(Boolean).at(-1) || t('training_core.common.empty')
  }
  function checkpointObjectLabel(artifact: JobCheckpointArtifactRef | null | undefined): string {
    if (!artifact) return t('training_core.common.empty')
    const logical = String(artifact.metadata?.logical_path || '').trim()
    if (logical) return objectName(logical)
    const name = String(artifact.name || '').trim()
    if (name) return objectName(name)
    return objectName(artifact.object_key)
  }
  function checkpointObjectHash(artifact: JobCheckpointArtifactRef | null | undefined): string {
    const hash = String(artifact?.sha256 || artifact?.object_key?.split('/').at(-1) || '')
    return /^[a-f0-9]{64}$/i.test(hash) ? `${hash.slice(0, 8)}…${hash.slice(-6)}` : ''
  }
  function checkpointObjectTitle(artifact: JobCheckpointArtifactRef | null | undefined): string {
    if (!artifact) return ''
    return Array.from(new Set([
      String(artifact.metadata?.logical_path || '').trim(),
      String(artifact.name || '').trim(),
      String(artifact.object_key || '').trim(),
    ].filter(Boolean))).join(' · ')
  }
  function checkpointPath(artifact: JobCheckpointArtifactRef | null | undefined): string {
    return String(artifact?.metadata?.logical_path || artifact?.object_key || artifact?.name || '').trim()
  }
  function checkpointStepLabel(item: JobCheckpointItem): string {
    const step = item.display_step !== undefined ? item.display_step : Number(item.step) > 0 ? item.step : null
    return step === null ? t('training_core.common.empty', '—') : String(step)
  }
  function checkpointStepTitle(item: JobCheckpointItem): string {
    if (item.step_source === 'filename') return t('training_core.jobDetail.checkpoints.stepFromFilename', '根据检查点文件名显示，训练未报告实际 Step')
    if (item.step_source === 'unknown' || checkpointStepLabel(item) === t('training_core.common.empty', '—')) return t('training_core.jobDetail.checkpoints.stepUnknown', '训练未报告 Step')
    return ''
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
  return {
    t,
    objectName,
    checkpointObjectLabel,
    checkpointObjectHash,
    checkpointObjectTitle,
    checkpointPath,
    checkpointStepLabel,
    checkpointStepTitle,
    formatBytes,
    artifactTypeLabel,
    artifactSourceLabel,
    retentionPolicyLabel,
  }
}
