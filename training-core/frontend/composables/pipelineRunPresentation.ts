import type { PipelineRunState, PipelineStepRunDetail } from '../types/pipeline.ts'

export interface PipelineRunLifecycleItem {
  key: string
  label: string
  state: PipelineRunState
  time: string | null
}

export interface PipelineRunLifecycleFallback {
  key: string
  label: string
  state: PipelineRunState
  time?: string | null
}

export function buildPipelineRunLifecycleItems(
  stepRuns: ReadonlyArray<PipelineStepRunDetail>,
  fallback: ReadonlyArray<PipelineRunLifecycleFallback>,
): PipelineRunLifecycleItem[] {
  if (stepRuns.length) {
    return stepRuns.map(step => ({
      key: step.step_run_id,
      label: step.step_name || step.step_key,
      state: step.state,
      time: step.finished_at || step.started_at,
    }))
  }
  return fallback.map(item => ({
    key: item.key,
    label: item.label,
    state: item.state,
    time: item.time || null,
  }))
}

export function selectActivePipelineJobId(stepRuns: ReadonlyArray<PipelineStepRunDetail>): string {
  return stepRuns.find(step => (step.state === 'running' || step.state === 'dispatching') && Boolean(step.job_id))?.job_id
    || stepRuns.find(step => Boolean(step.job_id))?.job_id
    || ''
}
