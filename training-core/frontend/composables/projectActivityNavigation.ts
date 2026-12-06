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
