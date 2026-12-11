<template>
  <v-container fluid class="dataset-profile-panel pa-0">
    <header class="dataset-profile-panel__toolbar">
      <div class="dataset-profile-panel__context">
        <v-btn v-if="!embedded" icon="mdi-arrow-left" variant="text" size="small" @click="goBack()" />
        <h2 v-if="!embedded" class="dataset-profile-panel__standalone-title">
          {{ t('training_core.datasetGovernance.profile.title', '数据画像') }}
        </h2>
        <span class="dataset-profile-panel__meta-pill">{{ versionScopeLabel }}</span>
        <v-chip v-if="profile" size="x-small" variant="tonal" :color="statusColor">{{ statusLabel }}</v-chip>
      </div>
      <div v-if="canWrite" class="dataset-profile-panel__actions">
        <v-btn
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          prepend-icon="mdi-chart-box-outline"
          :loading="building"
          @click="buildProfile"
        >
          {{ t('training_core.datasetGovernance.profile.build', '构建画像') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="profile?.status === 'failed'" type="error" variant="tonal" density="compact">
      {{ profile.error_message }}
    </v-alert>
    <v-alert v-if="loadError" type="error" variant="tonal" density="compact" role="alert">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn variant="text" color="error" size="small" :disabled="loading" @click="loadProfile">
          {{ t('training_core.datasetGovernance.profile.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>

    <div v-if="loading" class="dataset-profile-panel__state">
      <v-progress-circular indeterminate size="22" width="2" color="primary" />
    </div>
    <div v-else-if="!profile && !loadError" class="dataset-profile-panel__empty">
      <span class="dataset-profile-panel__empty-icon" aria-hidden="true">
        <v-icon icon="mdi-chart-box-outline" size="22" color="primary" />
      </span>
      <strong class="dataset-profile-panel__empty-title">{{ t('training_core.datasetGovernance.profile.empty.title', '无画像') }}</strong>
      <p class="dataset-profile-panel__empty-desc">{{ canWrite
        ? t('training_core.datasetGovernance.profile.empty.text', '点击「构建画像」开始分析数据集版本')
        : t('training_core.datasetGovernance.profile.empty.readonlyText', '当前账号只有查看权限，暂无画像时请联系项目管理员处理') }}</p>
    </div>
    <template v-else-if="profile">
      <section class="dataset-profile-panel__kpis">
        <div class="dataset-profile-panel__kpi">
          <span class="dataset-profile-panel__kpi-label">{{ t('training_core.datasetGovernance.profile.fileCount', '文件数') }}</span>
          <strong class="dataset-profile-panel__kpi-value">{{ summary.file_count ?? 0 }}</strong>
        </div>
        <div class="dataset-profile-panel__kpi">
          <span class="dataset-profile-panel__kpi-label">{{ t('training_core.datasetGovernance.profile.totalSize', '总大小') }}</span>
          <strong class="dataset-profile-panel__kpi-value">{{ formatSize(summary.total_size_bytes ?? 0) }}</strong>
        </div>
        <div v-if="mimeTypeDist && Object.keys(mimeTypeDist).length > 0" class="dataset-profile-panel__kpi dataset-profile-panel__kpi--wide">
          <span class="dataset-profile-panel__kpi-label">{{ t('training_core.datasetGovernance.profile.mimeType', 'MIME 类型') }}</span>
          <div class="dataset-profile-panel__mime-list">
            <span v-for="(count, mime) in mimeTypeDist" :key="mime" class="dataset-profile-panel__mime-tag">
              <code>{{ mime }}</code>
              <span>{{ count }}</span>
            </span>
          </div>
        </div>
      </section>

      <section v-if="columns && columns.length > 0" class="dataset-profile-panel__section">
        <header class="dataset-profile-panel__section-head">
          <v-icon icon="mdi-table-column" size="16" color="primary" aria-hidden="true" />
          <h3>{{ t('training_core.datasetGovernance.profile.columns', '列统计') }}</h3>
          <span class="dataset-profile-panel__count">{{ columns.length }}</span>
        </header>
        <v-data-table
          :headers="columnHeaders"
          :items="columns"
          density="compact"
          :items-per-page="20"
          :hide-default-footer="columns.length <= 20"
          class="dataset-profile-panel__table"
        >
          <template #[`item.name`]="{ value }">
            <code class="dataset-profile-panel__mono">{{ value }}</code>
          </template>
          <template #[`item.dtype`]="{ value }">
            <span class="dataset-profile-panel__type-tag">{{ value }}</span>
          </template>
          <template #[`item.nullable`]="{ value }">
            <v-icon :icon="value ? 'mdi-check-circle' : 'mdi-close-circle'" :color="value ? 'success' : 'error'" size="17" />
          </template>
          <template #[`item.missing_rate`]="{ value }">
            <span class="dataset-profile-panel__mono">{{ value != null ? (value * 100).toFixed(1) + '%' : '-' }}</span>
          </template>
          <template #[`item.unique_count`]="{ value }">
            <span class="dataset-profile-panel__mono">{{ value ?? '-' }}</span>
          </template>
        </v-data-table>
      </section>
    </template>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { formatSize } from './composables/useFormatting.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

interface DatasetProfileSummary {
  file_count?: number
  total_size_bytes?: number
  mime_type_dist?: Record<string, number>
}

interface DatasetProfileColumn {
  name: string
  dtype: string
  nullable: boolean
  missing_rate?: number
  unique_count?: number | null
  min?: number | null
  max?: number | null
  mean?: number | null
  top_values?: Array<{ value: string; count: number }>
  unhashable_values?: boolean
}

interface DatasetProfile {
  id: string
  dataset_version_id: string
  project_id: string
  profile_hash: string
  summary_json: DatasetProfileSummary
  schema_summary_json: Record<string, unknown>
  columns_json: DatasetProfileColumn[]
  status: string
  error_message: string
  created_by_id: number
  created_at: string
}

const props = withDefaults(defineProps<{
  datasetId?: string
  versionId?: string
  versionLabel?: string
  canWrite?: boolean
  embedded?: boolean
}>(), {
  datasetId: '',
  versionId: '',
  versionLabel: '',
  canWrite: false,
  embedded: false,
})

const route = useRoute()
const router = useRouter()
const { apiCall, showSuccess, showError } = useTrainingApi()
const { t } = useTrainingI18n()

const embedded = computed(() => props.embedded)
const canWrite = computed(() => props.canWrite)
const datasetId = computed(() => props.datasetId || trainingRouteParam(route, 'datasetId'))
const { goBack } = useTrainingPageBack({
  fallback: () => datasetId.value
    ? `/plugins/training-core/datasets/${datasetId.value}`
    : '/plugins/training-core/projects',
})
const versionId = computed(() => props.versionId || String(route.params.versionId || ''))
const versionScopeLabel = computed(() => props.versionLabel
  ? t('training_core.datasetGovernance.versionScope', '版本：{version}', { version: props.versionLabel })
  : t('training_core.datasetGovernance.currentVersion', '当前版本'))

const profile = ref<DatasetProfile | null>(null)
const loading = ref(false)
const loadError = ref('')
const building = ref(false)

const summary = computed<DatasetProfileSummary>(() => {
  if (!profile.value) return {}
  return profile.value.summary_json || {}
})

const columns = computed<DatasetProfileColumn[]>(() => {
  if (!profile.value) return []
  return profile.value.columns_json || []
})

const mimeTypeDist = computed(() => summary.value.mime_type_dist || {})

const statusColor = computed(() => {
  if (!profile.value) return 'grey'
  const s = profile.value.status
  if (s === 'completed') return 'success'
  if (s === 'pending') return 'warning'
  if (s === 'failed') return 'error'
  return 'grey'
})

const statusLabel = computed(() => {
  const s = profile.value?.status || ''
  const knownStatuses = new Set(['pending', 'completed', 'failed'])
  return knownStatuses.has(s)
    ? t(`training_core.datasetGovernance.profile.status.${s}`, s)
    : t('training_core.datasetGovernance.profile.status.unknown', '未知状态')
})

const columnHeaders = computed(() => [
  { title: t('training_core.datasetGovernance.profile.headers.name', '名称'), key: 'name' },
  { title: t('training_core.datasetGovernance.profile.headers.type', '类型'), key: 'dtype' },
  { title: t('training_core.datasetGovernance.profile.headers.nullable', '可为空'), key: 'nullable' },
  { title: t('training_core.datasetGovernance.profile.headers.missing', '缺失率'), key: 'missing_rate' },
  { title: t('training_core.datasetGovernance.profile.headers.unique', '唯一值'), key: 'unique_count' },
])

async function loadProfile(): Promise<void> {
  if (!datasetId.value || !versionId.value) return
  loading.value = true
  loadError.value = ''
  try {
    const data = await apiCall<DatasetProfile>(
      c => c.get<DatasetProfile>(trainingEndpoints.governance.profile(datasetId.value, versionId.value)),
      { silent: true },
    )
    profile.value = data
  } catch {
    profile.value = null
    loadError.value = t('training_core.datasetGovernance.profile.errors.loadFailed', '数据画像加载失败，请重试')
  } finally {
    loading.value = false
  }
}

// 提交构建后的有界轮询：构建是异步 worker 任务，单次 2s 延迟往往停在
// pending，用户会误以为失败。这里按 2.5s 间隔轮询直到 profile 不再是
// pending，最多 40 次（约 100s），到顶后停止并保留当前状态供手动刷新。
const BUILD_POLL_INTERVAL_MS = 2500
const BUILD_POLL_MAX_ATTEMPTS = 40
let buildPollTimer: ReturnType<typeof setTimeout> | undefined
let buildPollActive = false

function stopBuildPoll(): void {
  if (buildPollTimer !== undefined) clearTimeout(buildPollTimer)
  buildPollTimer = undefined
  buildPollActive = false
}

async function pollBuildProfile(attempt: number): Promise<void> {
  if (!buildPollActive) return
  await loadProfile()
  const status = profile.value?.status
  if (status !== 'pending' || attempt >= BUILD_POLL_MAX_ATTEMPTS) {
    stopBuildPoll()
    return
  }
  buildPollTimer = setTimeout(() => {
    buildPollTimer = undefined
    void pollBuildProfile(attempt + 1)
  }, BUILD_POLL_INTERVAL_MS)
}

async function buildProfile(): Promise<void> {
  if (!datasetId.value || !versionId.value) return
  building.value = true
  try {
    await apiCall(
      c => c.post(trainingEndpoints.governance.buildProfile(datasetId.value, versionId.value)),
    )
    showSuccess(t('training_core.datasetGovernance.messages.buildSubmitted', '画像构建已提交'))
    stopBuildPoll()
    buildPollActive = true
    void pollBuildProfile(1)
  } catch {
    showError(t('training_core.datasetGovernance.profile.errors.buildFailed', '画像构建提交失败，请重试'))
  } finally {
    building.value = false
  }
}

onMounted(() => void loadProfile())
onBeforeUnmount(() => stopBuildPoll())
</script>

<style scoped>
.dataset-profile-panel {
  display: grid;
  gap: 16px;
}

.dataset-profile-panel__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
}

.dataset-profile-panel__context {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.dataset-profile-panel__standalone-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-profile-panel__meta-pill {
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 9px;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.74);
  font-size: 12px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.dataset-profile-panel__actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.dataset-profile-panel__state,
.dataset-profile-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 40px 20px;
  border: 1px dashed rgba(var(--v-border-color), 0.22);
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.1);
  text-align: center;
}

.dataset-profile-panel__empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
  margin-bottom: 2px;
}

.dataset-profile-panel__empty-title {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-profile-panel__empty-desc {
  margin: 0;
  max-width: 440px;
  font-size: 13px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.dataset-profile-panel__kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
}

.dataset-profile-panel__kpi {
  padding: 14px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.dataset-profile-panel__kpi--wide {
  grid-column: span 2;
}

.dataset-profile-panel__kpi-label {
  display: block;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-profile-panel__kpi-value {
  display: block;
  margin-top: 4px;
  font-size: 20px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-profile-panel__mime-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}

.dataset-profile-panel__mime-tag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: 6px;
  background: rgba(var(--v-theme-surface-variant), 0.22);
  font-size: 11.5px;
}

.dataset-profile-panel__mime-tag code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

.dataset-profile-panel__mime-tag span {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: rgb(var(--v-theme-primary));
}

.dataset-profile-panel__section {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.dataset-profile-panel__section-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.dataset-profile-panel__section-head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-profile-panel__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.dataset-profile-panel__table {
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
}

.dataset-profile-panel__table :deep(th) {
  font-size: 12px !important;
  font-weight: 600 !important;
  color: rgba(var(--v-theme-on-surface), 0.65) !important;
}

.dataset-profile-panel__table :deep(th:first-child),
.dataset-profile-panel__table :deep(td:first-child) {
  padding-left: 16px !important;
}

.dataset-profile-panel__table :deep(th:last-child),
.dataset-profile-panel__table :deep(td:last-child) {
  padding-right: 16px !important;
}

.dataset-profile-panel__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

.dataset-profile-panel__type-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 5px;
  background: rgba(var(--v-theme-primary), 0.09);
  color: rgb(var(--v-theme-primary));
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-weight: 600;
}

@media (max-width: 600px) {
  .dataset-profile-panel__kpi--wide {
    grid-column: span 1;
  }
}
</style>
