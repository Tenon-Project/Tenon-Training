export const datasetGovernanceTabs = ['schema', 'profile', 'quality', 'slices'] as const
export type DatasetGovernanceTab = typeof datasetGovernanceTabs[number]
export type DatasetDetailTab = 'overview' | 'files' | 'versions' | DatasetGovernanceTab | 'tags' | 'configs'

export function datasetDetailTab(value: unknown, canReadGovernance: boolean): DatasetDetailTab {
  const requested = typeof value === 'string' ? value : 'overview'
  const normalized = requested === 'governance' ? 'schema' : requested
  if (normalized === 'overview' || normalized === 'files' || normalized === 'versions'
    || normalized === 'tags' || normalized === 'configs') {
    return normalized
  }
  return canReadGovernance && datasetGovernanceTabs.includes(normalized as DatasetGovernanceTab)
    ? normalized as DatasetGovernanceTab : 'overview'
}
