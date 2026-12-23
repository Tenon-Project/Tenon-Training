import { sameUuid } from '../utils/uuid.ts'

export function canOpenProjectActivity(options: {
  id: string
  projectId: string
  items: ReadonlyArray<{ id: string; project_id?: string }>
  permitted: boolean
  loading: boolean
  readState: 'available' | 'forbidden' | 'error'
}): boolean {
  return !options.loading && options.permitted && options.readState === 'available'
    && options.items.some(item => sameUuid(item.id, options.id) && sameUuid(item.project_id || '', options.projectId))
}

export function canLocateJobExperiment(options: {
  experimentId: string
  jobs: ReadonlyArray<{ experiment_id?: string | null; experiment_name?: string | null }>
  permitted: boolean
  loading: boolean
  readState: 'available' | 'forbidden' | 'error'
}): boolean {
  return Boolean(options.experimentId) && !options.loading && options.permitted
    && options.readState === 'available'
    && options.jobs.some(job => Boolean(job.experiment_name?.trim()) && sameUuid(job.experiment_id || '', options.experimentId))
}
