import { watch, type Ref } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import { sameUuid } from '../utils/uuid.ts'
import type { EnvPresetListItem } from '../types/envPresetList.ts'

export function queryPage(value: unknown): number {
  return typeof value === 'string' && /^[1-9]\d{0,5}$/.test(value) ? Number(value) : 1
}
export function queryResource(value: unknown): string {
  return typeof value === 'string' && value.length > 0 && value.length <= 100 ? value : ''
}
export function useEnvPresetNavigation(options: {
  items: Ref<EnvPresetListItem[]>; projectId: Readonly<Ref<string>>; page: Ref<number>; ready: Readonly<Ref<boolean>>
  selectedId: Ref<string>; open: Ref<boolean>; unavailable: Ref<boolean>
}) {
  const route = useRoute(), router = useRouter()
  let hadLink = false
  watch(() => [route.query.presetId, options.ready.value, options.items.value, options.projectId.value] as const, () => {
    if (!options.ready.value) return
    const raw = route.query.presetId
    if (raw === undefined) {
      if (hadLink) options.open.value = false
      options.unavailable.value = false; hadLink = false
      return
    }
    hadLink = true
    const id = queryResource(raw)
    const item = options.items.value.find(row => id && sameUuid(row.id, id) && sameUuid(row.project_id, options.projectId.value))
    options.unavailable.value = !item
    options.open.value = Boolean(item)
    if (item) options.selectedId.value = item.id
  }, { immediate: true })
  watch(() => route.query.presetPage, value => { options.page.value = queryPage(value) })
  async function select(item: EnvPresetListItem): Promise<void> {
    if (!options.ready.value || !options.items.value.some(row => sameUuid(row.id, item.id) && sameUuid(row.project_id, options.projectId.value))) return
    options.selectedId.value = item.id
    options.open.value = true
    options.unavailable.value = false
    const query: LocationQuery = { ...route.query, presetId: item.id, presetPage: String(options.page.value) }
    delete query.versionId; delete query.versionPage
    await router.push({ query, hash: route.hash })
  }
  async function close(): Promise<void> {
    options.open.value = false
    options.unavailable.value = false
    const query = { ...route.query }
    delete query.presetId; delete query.versionId; delete query.versionPage
    await router.push({ query, hash: route.hash })
  }
  return { select, close }
}
