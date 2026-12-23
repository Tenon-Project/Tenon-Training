<template>
  <v-container fluid class="dataset-slice-manager pa-0">
    <header class="dataset-slice-manager__toolbar">
      <div class="dataset-slice-manager__context">
        <v-btn v-if="!embedded" icon="mdi-arrow-left" variant="text" size="small" @click="goBack()" />
        <h2 v-if="!embedded" class="dataset-slice-manager__standalone-title">
          {{ t('training_core.datasetGovernance.slice.title', '数据切片') }}
        </h2>
        <span class="dataset-slice-manager__meta-pill">{{ versionScopeLabel }}</span>
        <span class="dataset-slice-manager__count">{{ slices.length }}</span>
      </div>
      <div class="dataset-slice-manager__actions">
        <v-btn
          v-if="canWrite"
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          prepend-icon="mdi-content-cut"
          @click="showCreateDialog = true"
        >
          {{ t('training_core.datasetGovernance.slice.create', '创建切片') }}
        </v-btn>
        <v-btn
          icon="mdi-refresh"
          size="x-small"
          variant="text"
          :loading="loading"
          :aria-label="t('training_core.common.actions.refresh', '刷新')"
          @click="loadSlices"
        />
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" density="compact" role="alert">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn variant="text" color="error" size="small" :disabled="loading" @click="loadSlices">
          {{ t('training_core.datasetGovernance.slice.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>
    <div v-else-if="loading && slices.length === 0" class="dataset-slice-manager__state">
      <v-progress-circular indeterminate size="22" width="2" color="primary" />
    </div>
    <div v-else-if="slices.length === 0" class="dataset-slice-manager__empty">
      <span class="dataset-slice-manager__empty-icon" aria-hidden="true">
        <v-icon icon="mdi-content-cut" size="22" color="primary" />
      </span>
      <strong class="dataset-slice-manager__empty-title">{{ t('training_core.datasetGovernance.slice.empty.title', '无切片') }}</strong>
      <p class="dataset-slice-manager__empty-desc">{{ canWrite
        ? t('training_core.datasetGovernance.slice.empty.text', '创建命名切片以标记数据子集')
        : t('training_core.datasetGovernance.slice.empty.readonlyText', '当前账号只有查看权限，暂无切片时请联系项目管理员处理') }}</p>
    </div>
    <section v-else class="dataset-slice-manager__table-shell">
      <v-data-table
        :headers="sliceHeaders"
        :items="displaySlices"
        :loading="loading"
        density="compact"
        :items-per-page="20"
        :hide-default-footer="displaySlices.length <= 20"
        class="dataset-slice-manager__table"
      >
        <template #[`item.content_hash`]="{ value }">
          <code class="dataset-slice-manager__mono">{{ value ? String(value).slice(0, 12) : '-' }}</code>
        </template>
        <template #[`item.sample_count`]="{ value }">
          <span class="dataset-slice-manager__mono">{{ value ?? 0 }}</span>
        </template>
        <template #[`item.created_at`]="{ item }">
          <span class="text-caption text-medium-emphasis">{{ formatDateTime(item.created_at) }}</span>
        </template>
        <template #[`item.actions`]="{ item }">
          <v-btn v-if="canWrite" icon="mdi-delete-outline" size="x-small" variant="text" color="error" :aria-label="t('training_core.datasetGovernance.actions.delete', '删除')" @click="requestDeleteSlice(item.id)" />
        </template>
      </v-data-table>
    </section>

    <v-dialog v-model="showCreateDialog" max-width="500">
      <v-card class="gov-dialog">
        <v-card-title class="gov-dialog__header">
          <span>{{ t('training_core.datasetGovernance.slice.create', '创建切片') }}</span>
          <v-btn icon="mdi-close" size="x-small" variant="text" @click="showCreateDialog = false" />
        </v-card-title>
        <v-card-text class="gov-dialog__body">
          <v-text-field v-model="newSlice.name" :label="t('training_core.datasetGovernance.slice.headers.name', '名称')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
          <v-text-field v-model="newSlice.path_prefix" :label="t('training_core.datasetGovernance.slice.pathPrefix', '路径前缀')" variant="outlined" density="compact" hide-details="auto" class="mb-3" />
          <v-text-field v-model.number="newSlice.sample_count" type="number" :label="t('training_core.datasetGovernance.slice.sampleCount', '样本数')" variant="outlined" density="compact" hide-details="auto" />
        </v-card-text>
        <v-card-actions class="gov-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="showCreateDialog = false">{{ t('training_core.datasetGovernance.actions.close', '关闭') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="creating" :disabled="creating || !newSlice.name.trim()" @click="createSlice">{{ t('training_core.datasetGovernance.slice.create', '创建切片') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="deleteDialog" max-width="400">
      <v-card class="gov-dialog">
        <v-card-title class="gov-dialog__header">{{ t('training_core.datasetGovernance.deleteConfirm.title', '确认删除') }}</v-card-title>
        <v-card-text class="gov-dialog__body">{{ t('training_core.datasetGovernance.deleteConfirm.text', '删除后不可恢复，确认继续吗？') }}</v-card-text>
        <v-card-actions class="gov-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="deleteDialog = false">{{ t('training_core.datasetGovernance.deleteConfirm.cancel', '取消') }}</v-btn>
          <v-btn color="error" variant="flat" size="small" rounded="lg" :loading="deleting" @click="deleteSlice">{{ t('training_core.datasetGovernance.deleteConfirm.confirm', '删除') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatDateTime } from './composables/useFormatting.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

interface DatasetSlice {
  id: string
  dataset_version_id: string
  project_id: string
  name: string
  description: string
  filter_expr: string
  sample_count: number
  content_hash: string
  created_by_id: number
  created_at: string
}

interface DatasetSliceRow extends DatasetSlice {
  filter_summary: string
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

const slices = ref<DatasetSlice[]>([])
const loading = ref(false)
const loadError = ref('')
const creating = ref(false)
const showCreateDialog = ref(false)
const deleteDialog = ref(false)
const deleting = ref(false)
const pendingDeleteSliceId = ref('')

const newSlice = ref({ name: '', path_prefix: '', sample_count: 0 })

const displaySlices = computed<DatasetSliceRow[]>(() => slices.value.map(slice => ({
  ...slice,
  filter_summary: filterSummary(slice.filter_expr),
})))

const sliceHeaders = computed(() => [
  { title: t('training_core.datasetGovernance.slice.headers.name', '名称'), key: 'name' },
  { title: t('training_core.datasetGovernance.slice.headers.filter', '过滤条件'), key: 'filter_summary' },
  { title: t('training_core.datasetGovernance.slice.headers.samples', '样本数'), key: 'sample_count' },
  { title: t('training_core.datasetGovernance.slice.headers.hash', '内容哈希'), key: 'content_hash' },
  { title: t('training_core.datasetGovernance.slice.headers.created', '创建时间'), key: 'created_at' },
  ...(canWrite.value ? [{ title: '', key: 'actions', sortable: false }] : []),
])

function filterSummary(filterExpr: string): string {
  const value = String(filterExpr || '').trim()
  if (!value) return t('training_core.datasetGovernance.slice.filterAll', '全部文件')
  try {
    const parsed: unknown = JSON.parse(value)
    if (isRecord(parsed) && typeof parsed.path_prefix === 'string' && Object.keys(parsed).length === 1) {
      return t('training_core.datasetGovernance.slice.filterPathPrefix', '路径前缀：{value}', { value: parsed.path_prefix })
    }
  } catch {
    // Legacy expressions remain opaque instead of being echoed as raw JSON.
  }
  return t('training_core.datasetGovernance.slice.filterConfigured', '已配置过滤条件')
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

async function loadSlices(): Promise<void> {
  if (!datasetId.value || !versionId.value) return
  loading.value = true
  loadError.value = ''
  try {
    const data = await apiCall<{ list: DatasetSlice[] }>(
      c => c.get<{ list: DatasetSlice[] }>(trainingEndpoints.governance.slices(datasetId.value, versionId.value)),
      { silent: true },
    )
    slices.value = data?.list || []
  } catch {
    slices.value = []
    loadError.value = t('training_core.datasetGovernance.slice.errors.loadFailed', '数据切片加载失败，请重试')
  } finally {
    loading.value = false
  }
}

async function createSlice(): Promise<void> {
  if (!datasetId.value || !versionId.value) return
  creating.value = true
  try {
    await apiCall(
      c => c.post(trainingEndpoints.governance.createSlice(datasetId.value, versionId.value), {
        name: newSlice.value.name,
        filter_expr: newSlice.value.path_prefix.trim()
          ? JSON.stringify({ path_prefix: newSlice.value.path_prefix.trim() })
          : '',
        sample_count: newSlice.value.sample_count,
      }),
    )
    showSuccess(t('training_core.datasetGovernance.messages.sliceCreated', '切片已创建'))
    showCreateDialog.value = false
    newSlice.value = { name: '', path_prefix: '', sample_count: 0 }
    void loadSlices()
  } catch {
    showError(t('training_core.datasetGovernance.slice.errors.createFailed', '切片创建失败，请重试'))
  } finally {
    creating.value = false
  }
}

function requestDeleteSlice(sliceId: string): void {
  pendingDeleteSliceId.value = sliceId
  deleteDialog.value = true
}

async function deleteSlice(): Promise<void> {
  if (!pendingDeleteSliceId.value) return
  deleting.value = true
  try {
    await apiCall(c => c.post(trainingEndpoints.governance.deleteSlice(pendingDeleteSliceId.value)))
    showSuccess(t('training_core.datasetGovernance.messages.sliceDeleted', '切片已删除'))
    deleteDialog.value = false
    pendingDeleteSliceId.value = ''
    void loadSlices()
  } catch {
    showError(t('training_core.datasetGovernance.slice.errors.deleteFailed', '切片删除失败，请重试'))
  } finally {
    deleting.value = false
  }
}

onMounted(() => void loadSlices())
</script>

<style scoped>
.dataset-slice-manager {
  display: grid;
  gap: 16px;
}

.dataset-slice-manager__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
}

.dataset-slice-manager__context {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.dataset-slice-manager__standalone-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-slice-manager__meta-pill {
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

.dataset-slice-manager__count {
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

.dataset-slice-manager__actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.dataset-slice-manager__state,
.dataset-slice-manager__empty {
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

.dataset-slice-manager__empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
  margin-bottom: 2px;
}

.dataset-slice-manager__empty-title {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-slice-manager__empty-desc {
  margin: 0;
  max-width: 440px;
  font-size: 13px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.dataset-slice-manager__table-shell {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
}

.dataset-slice-manager__table {
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
}

.dataset-slice-manager__table :deep(th) {
  font-size: 12px !important;
  font-weight: 600 !important;
  color: rgba(var(--v-theme-on-surface), 0.65) !important;
  background: rgba(var(--v-theme-surface-variant), 0.18) !important;
}

.dataset-slice-manager__table :deep(th:first-child),
.dataset-slice-manager__table :deep(td:first-child) {
  padding-left: 16px !important;
}

.dataset-slice-manager__table :deep(th:last-child),
.dataset-slice-manager__table :deep(td:last-child) {
  padding-right: 16px !important;
}

.dataset-slice-manager__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

.gov-dialog {
  border-radius: 10px !important;
}

.gov-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 48px;
  padding: 12px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
}

.gov-dialog__body {
  padding: 20px !important;
}

.gov-dialog__footer {
  min-height: 52px;
  padding: 12px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  gap: 8px;
}
</style>
