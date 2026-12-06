import { watch, type Ref } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import type { PipelineListItem } from '../types/pipeline.ts'

export function pipelineSelection(query: LocationQuery, items: PipelineListItem[], projectId: string): PipelineListItem | null {
  const value = query.pipelineId
  if (typeof value !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)) return null
  return items.find(item => item.pipeline_id === value && item.project_id === projectId) ?? null
}

export function usePipelineListNavigation(options: {
  items: Ref<PipelineListItem[]>; projectId: Ref<string>; ready: Ref<boolean>
  select: (item: PipelineListItem) => void; clear: () => void; invalid: () => void
}) {
  const route = useRoute()
  const router = useRouter()
  let selectedId = ''
  watch(() => [route.query.pipelineId, options.projectId.value, options.ready.value, options.items.value] as const, () => {
    if (!options.ready.value) return
    const item = pipelineSelection(route.query, options.items.value, options.projectId.value)
    if (item) {
      if (selectedId !== item.pipeline_id) { selectedId = item.pipeline_id; options.select(item) }
      return
    }
    selectedId = ''
    options.clear()
    if (route.query.pipelineId !== undefined) options.invalid()
  }, { immediate: true })
  async function open(item: PipelineListItem): Promise<void> {
    if (item.project_id !== options.projectId.value) return
    await router.push({ query: { ...route.query, pipelineId: item.pipeline_id } })
  }
  async function close(): Promise<void> {
    selectedId = ''
    options.clear()
    const query = { ...route.query }
    delete query.pipelineId
    await router.push({ query })
  }
  return { open, close }
}
