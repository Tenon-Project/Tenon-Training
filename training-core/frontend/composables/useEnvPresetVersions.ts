import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import type { EnvPresetVersionItem } from '../types/envPresetVersions.ts'
import { sameUuid, canonicalUuid } from '../utils/uuid.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { useDeleteApproval } from './useDeleteApproval.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'

interface VersionPage { list: EnvPresetVersionItem[]; currentPage: number; maxPage: number }
interface DeleteResponse { deleted?: boolean; state?: string; approval_id?: string; version_id?: string }
interface BuildResponse { id?: string; status?: string; cache_key?: string }
export function useEnvPresetVersions(options: {
  projectId: Readonly<Ref<string>>; presetId: Readonly<Ref<string>>; refreshKey: Readonly<Ref<number>>
  canWrite: Readonly<Ref<boolean>>; canDelete: Readonly<Ref<boolean>>
  changed: () => void
  initialPage?: Readonly<Ref<number>>
  strictSelection?: Readonly<Ref<boolean>>
  /** 构建提交成功后回调，用于立刻打开构建日志弹窗。 */
  onBuildSubmitted?: (row: EnvPresetVersionItem) => void
}) {
  const { apiCall, confirm, showSuccess, showError } = useTrainingApi()
  const approval = useDeleteApproval()
  const { t } = useTrainingI18n()
  const versions = ref<EnvPresetVersionItem[]>([])
  const selectedVersionId = ref('')
  const loading = ref(false)
  const loadError = ref(false)
  const buildingId = ref('')
  const deletingId = ref('')
  const page = ref(1)
  const maxPage = ref(1)
  let serial = 0
  let destroyed = false
  let abort: AbortController | null = null
  const selectedVersion = computed(() => versions.value.find(row => row.id === selectedVersionId.value) ?? (options.strictSelection?.value ? null : versions.value[0] ?? null))
  const busy = computed(() => loading.value || Boolean(buildingId.value || deletingId.value))
  const hasMore = computed(() => page.value < maxPage.value)
  const currentResource = (row: EnvPresetVersionItem) => versions.value.some(item => item.id === row.id)
    && sameUuid(row.project_id, options.projectId.value)
    && sameUuid(row.preset_id, options.presetId.value)

  function reset(): void {
    serial++
    abort?.abort()
    loading.value = false
    versions.value = []
    selectedVersionId.value = ''
    loadError.value = false
    page.value = 1
    maxPage.value = 1
  }
  async function load(append = false): Promise<void> {
    const project = options.projectId.value
    const preset = options.presetId.value
    if (destroyed || !project || !preset || (append && (loading.value || !hasMore.value))) return
    abort?.abort()
    const controller = new AbortController()
    abort = controller
    const request = ++serial
    const targetPage = append ? page.value + 1 : options.initialPage?.value ?? 1
    const current = () => !destroyed && serial === request && project === options.projectId.value && preset === options.presetId.value
    loading.value = true
    loadError.value = false
    try {
      const response = await apiCall<VersionPage>(client => client.get(trainingEndpoints.projects.envPresetVersions(project, preset), {
        params: { page: targetPage, pageSize: 20 }, signal: controller.signal,
      }), { silent: true })
      if (!current()) return
      if (!response || !Array.isArray(response.list)) throw new Error('Version collection unavailable')
      const ids = new Set(append ? versions.value.map(row => canonicalUuid(row.id)) : [])
      for (const row of response.list) {
        if (!row || typeof row.id !== 'string' || !row.id || !['docker', 'venv'].includes(row.kind)
          || !Number.isSafeInteger(row.version) || row.version < 1
          || typeof row.project_id !== 'string' || !sameUuid(row.project_id, project)
          || typeof row.preset_id !== 'string' || !sameUuid(row.preset_id, preset)
          || (row.spec_json != null && (typeof row.spec_json !== 'object' || Array.isArray(row.spec_json)))
          || (row.created_at != null && typeof row.created_at !== 'string')
          || (row.wheelhouse != null && (typeof row.wheelhouse !== 'object' || Array.isArray(row.wheelhouse)))
          || (row.wheelhouse != null && (typeof row.wheelhouse.status !== 'string' || !['pending', 'building', 'ready', 'failed'].includes(row.wheelhouse.status)))
          // id 用于订阅构建日志流；后端总会返回，缺失时仅降级为不可订阅而非整批拒绝。
          || (row.wheelhouse != null && row.wheelhouse.id != null && typeof row.wheelhouse.id !== 'string')
          || ids.has(canonicalUuid(row.id))) throw new Error('Version collection scope invalid')
        ids.add(canonicalUuid(row.id))
      }
      const pages = response.maxPage
      if (!Number.isSafeInteger(pages) || pages < 0 || response.currentPage !== targetPage
        || (targetPage < pages && response.list.length !== 20) || (pages > 0 && !response.list.length) || (pages === 0 && response.list.length)) throw new Error('Version pagination invalid')
      versions.value = append ? [...versions.value, ...response.list] : response.list
      page.value = targetPage
      maxPage.value = pages
      if (!versions.value.some(row => row.id === selectedVersionId.value)) selectedVersionId.value = versions.value[0]?.id ?? ''
    } catch {
      if (!current()) return
      if (!append) { versions.value = []; selectedVersionId.value = '' }
      loadError.value = true
    } finally {
      if (current()) loading.value = false
    }
  }
  function canBuild(row: EnvPresetVersionItem): boolean {
    return options.canWrite.value && row.kind === 'venv' && !['pending', 'building'].includes(row.wheelhouse?.status ?? '')
  }
  async function onDelete(row: EnvPresetVersionItem): Promise<void> {
    if (destroyed || busy.value || !options.canDelete.value || !currentResource(row)) return
    const preset = options.presetId.value
    const generation = serial
    const current = () => !destroyed && serial === generation && preset === options.presetId.value
    deletingId.value = row.id
    try {
      if (!await confirm(t('training_core.common.confirmAction', '确认操作'), t('training_core.envPresetVersions.confirm.delete', '删除版本 "{version}" 需要审批，确认提交？', { version: t('training_core.envPresetVersions.versionLabel', 'v{version}', { version: row.version }) }))) return
      if (!current() || !currentResource(row) || !options.canDelete.value) return
      const result = await apiCall<DeleteResponse>(client => client.post(trainingEndpoints.envPresets.deleteVersion(preset, row.id), approval.payload(row.id)), { silent: true })
      if (!current()) return
      if (!result || (result.deleted !== undefined && typeof result.deleted !== 'boolean') || (result.version_id && !sameUuid(result.version_id, row.id))) throw new Error('Version deletion response invalid')
      if (!await approval.completed(row.id, result, current) || !current()) return
      showSuccess(t('training_core.envPresetVersions.messages.deleted', '版本已删除'))
      const project = options.projectId.value
      const reload = load()
      const reloadGeneration = serial
      await reload
      if (!destroyed && serial === reloadGeneration && preset === options.presetId.value && project === options.projectId.value) options.changed()
    } catch {
      if (current()) showError(t('training_core.envPresetVersions.messages.deleteFailed', '提交删除请求失败，请重试'))
    } finally { deletingId.value = '' }
  }
  async function onBuildWheelhouse(row: EnvPresetVersionItem): Promise<void> {
    if (destroyed || busy.value || !currentResource(row) || !canBuild(row)) return
    const preset = options.presetId.value
    const generation = serial
    const current = () => !destroyed && serial === generation && preset === options.presetId.value
    buildingId.value = row.id
    try {
      const result = await apiCall<BuildResponse>(client => client.post(trainingEndpoints.envPresets.buildWheelhouse(preset, row.id), { force: true }), { silent: true })
      if (!current()) return
      if (!result || !result.status || !['pending', 'building', 'ready', 'failed'].includes(result.status)) throw new Error('Wheelhouse response unavailable')
      showSuccess(t('training_core.envPresetVersions.messages.buildSubmitted', 'wheel 缓存构建已提交'))
      // 先回调再刷新列表：load() 会推进 serial，之后 current() 恒为 false。
      if (current()) options.onBuildSubmitted?.(row)
      await load()
    } catch {
      if (current()) showError(t('training_core.envPresetVersions.messages.buildFailed', '提交 wheel 缓存构建失败，请重试'))
    } finally { buildingId.value = '' }
  }
  watch([options.projectId, options.presetId], () => { reset(); void load() }, { immediate: true, flush: 'sync' })
  watch(options.refreshKey, () => { reset(); void load() })
  if (options.initialPage) watch(options.initialPage, value => { if (page.value !== value) { reset(); void load() } })
  onUnmounted(() => { destroyed = true; reset() })
  return { versions, selectedVersionId, selectedVersion, loading, loadError, buildingId, deletingId, busy, hasMore, page, load, onDelete, onBuildWheelhouse, canBuild, readGeneration: () => serial }
}
