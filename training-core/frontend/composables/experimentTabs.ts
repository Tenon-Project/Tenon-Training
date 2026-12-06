export type ExperimentTab = 'overview' | 'jobs' | 'tracking' | 'reports'

export function parseExperimentTab(value: unknown, permissions: { jobs: boolean; tracking: boolean; reports: boolean }): ExperimentTab {
  if (value === 'jobs' && permissions.jobs) return 'jobs'
  if (value === 'tracking' && permissions.tracking) return 'tracking'
  if (value === 'reports' && permissions.reports) return 'reports'
  return 'overview'
}
