import type { TrainingI18n } from '../composables/useTrainingI18n.ts'

export function jobPriorityOptions(t: TrainingI18n['t']) {
  return [
    { label: t('training_core.jobSubmit.priority.normal', '普通'), value: 0 },
    { label: t('training_core.jobSubmit.priority.high', '高'), value: 5 },
    { label: t('training_core.jobSubmit.priority.urgent', '紧急'), value: 10 },
  ]
}

export function formatJobPriority(value: number | string | null | undefined, t: TrainingI18n['t'], empty = '—'): string {
  if (value == null || (typeof value === 'string' && !value.trim())) return empty
  const numeric = typeof value === 'number' || /^-?\d+$/.test(value.trim()) ? Number(value) : NaN
  return jobPriorityOptions(t).find(option => option.value === numeric)?.label ?? String(value)
}
