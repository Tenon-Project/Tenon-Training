import { onUnmounted, ref, watch, type Ref } from 'vue'
import type { EnvPresetListItem } from '../types/envPresetList.ts'
import { sameUuid } from '../utils/uuid.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

interface ListResponse { list: EnvPresetListItem[]; maxPage?: number; currentPage?: number; project_name?: string }
export function useEnvPresetCatalog(options: {
  projectId: Readonly<Ref<string>>; page: Ref<number>; pageSize: number
  search: Readonly<Ref<string>>; framework: Readonly<Ref<string>>; status: Readonly<Ref<string>>
  selectedId: Ref<string>; detailOpen: Ref<boolean>
  autoOpen?: () => boolean
}) {
  const { apiCall } = useTrainingApi()
  const { t } = useTrainingI18n()
  const presets = ref<EnvPresetListItem[]>([])
  const loading = ref(false)
  const loadError = ref('')
  const readFailed = ref(false)
  const projectName = ref('')
  const maxPage = ref(0)
  let serial = 0
  let destroyed = false
  let controller: AbortController | null = null

  function invalidate(): void {
    serial++
    controller?.abort()
    loading.value = false
    presets.value = []
    projectName.value = ''
    loadError.value = ''
    readFailed.value = false
    maxPage.value = 0
    options.selectedId.value = ''
    options.detailOpen.value = false
  }
  watch(options.projectId, invalidate, { flush: 'sync' })

  async function load(): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed) return
    controller?.abort()
    const request = ++serial
    const abort = new AbortController()
    controller = abort
    const current = () => !destroyed && serial === request && options.projectId.value === project
    loading.value = true
    loadError.value = ''
    try {
      const response = await apiCall<ListResponse>(client => client.get(trainingEndpoints.projects.envPresets(project, {
        page: options.page.value, pageSize: options.pageSize, search: options.search.value.trim(),
        framework: options.framework.value || undefined, status: options.status.value === 'all' ? undefined : options.status.value,
      }), { signal: abort.signal }), { silent: true })
      if (!current()) return
      if (!response || !Array.isArray(response.list) || response.list.some(item => !sameUuid(item.project_id, project))) throw new Error('Invalid preset collection scope')
      presets.value = response.list
      readFailed.value = false
      maxPage.value = Math.max(0, Number(response.maxPage ?? 0))
      options.page.value = Math.max(1, Number(response.currentPage ?? options.page.value))
      if (!presets.value.some(item => item.id === options.selectedId.value)) {
        options.selectedId.value = presets.value[0]?.id ?? ''
        options.detailOpen.value = Boolean(options.selectedId.value) && (options.autoOpen?.() ?? true)
      }
      if (typeof response.project_name === 'string' && response.project_name.trim()) projectName.value = response.project_name.trim()
      else if (!projectName.value) {
        try {
        const summary = await apiCall<{ name?: string }>(client => client.get(trainingEndpoints.projects.detail(project), { signal: abort.signal }), { silent: true })
        if (current()) projectName.value = typeof summary?.name === 'string' ? summary.name.trim() : ''
        } catch {
          if (current()) projectName.value = ''
        }
      }
    } catch {
      if (!current()) return
      presets.value = []
      options.selectedId.value = ''
      options.detailOpen.value = false
      maxPage.value = 0
      loadError.value = t('training_core.envPresetList.errors.load', '环境预设加载失败，请稍后重试。')
      readFailed.value = true
    } finally {
      if (current()) loading.value = false
    }
  }
  onUnmounted(() => { destroyed = true; invalidate() })
  return { presets, loading, loadError, readFailed, projectName, maxPage, load, readGeneration: () => serial }
}
