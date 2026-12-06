import type { useTrainingApi } from './useTrainingApi.ts'
import { loadDatasetList } from './loadDatasetList.ts'
import { loadDatasetVersions, type DatasetVersionEntry } from './loadDatasetVersions.ts'
import type { DatasetListItem } from '../utils/datasetList.ts'

export interface ProjectDatasetReference {
  dataset: DatasetListItem
  versions: DatasetVersionEntry[]
}

export async function loadProjectDatasetReferences(apiCall: ReturnType<typeof useTrainingApi>['apiCall'], projectId: string, isCurrent: () => boolean = () => true): Promise<ProjectDatasetReference[]> {
  const datasets = await loadDatasetList(apiCall, projectId, isCurrent)
  const groups: ProjectDatasetReference[] = new Array(datasets.length)
  let nextIndex = 0
  let active = true
  const current = () => active && isCurrent()
  await Promise.all(Array.from({ length: Math.min(3, datasets.length) }, async () => {
    while (nextIndex < datasets.length) {
      if (!current()) throw new Error('Dataset references loading cancelled')
      const index = nextIndex++
      const dataset = datasets[index]
      try {
        const versions = await loadDatasetVersions(apiCall, projectId, dataset.id, current)
        if (!current()) throw new Error('Dataset references loading cancelled')
        groups[index] = { dataset, versions }
      } catch (error) {
        active = false
        throw error
      }
    }
  }))
  if (!current()) throw new Error('Dataset references loading cancelled')
  return groups
}
