import { ref, watch, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { sameUuid } from '../utils/uuid.ts'
import { queryResource } from './useEnvPresetNavigation.ts'
import type { EnvPresetVersionItem } from '../types/envPresetVersions.ts'

export function useEnvPresetVersionNavigation(options: {
  items: Ref<EnvPresetVersionItem[]>; selectedId: Ref<string>; loading: Ref<boolean>; failed: Ref<boolean>
  projectId: Readonly<Ref<string>>; presetId: Readonly<Ref<string>>; page: Ref<number>
}) {
  const route = useRoute(), router = useRouter()
  const unavailable = ref(false)
  watch(() => [route.query.versionId, options.items.value, options.loading.value, options.failed.value, options.presetId.value] as const, () => {
    if (options.loading.value || options.failed.value) return
    const raw = route.query.versionId
    if (raw === undefined) { unavailable.value = false; options.selectedId.value = options.items.value[0]?.id ?? ''; return }
    const id = queryResource(raw)
    const row = options.items.value.find(item => id && sameUuid(item.id, id) && sameUuid(item.preset_id, options.presetId.value) && sameUuid(item.project_id, options.projectId.value))
    unavailable.value = !row
    options.selectedId.value = row?.id ?? ''
  }, { immediate: true, flush: 'sync' })
  async function select(row: EnvPresetVersionItem): Promise<void> {
    if (options.loading.value || options.failed.value || !options.items.value.some(item => sameUuid(item.id, row.id)) || !sameUuid(row.project_id, options.projectId.value) || !sameUuid(row.preset_id, options.presetId.value)) return
    await router.push({ query: { ...route.query, presetId: options.presetId.value, versionId: row.id, versionPage: String(options.page.value) }, hash: route.hash })
  }
  async function latest(): Promise<void> {
    const query = { ...route.query }
    delete query.versionId; delete query.versionPage
    options.selectedId.value = ''; unavailable.value = false
    await router.push({ query, hash: route.hash })
  }
  return { unavailable, select, latest }
}
