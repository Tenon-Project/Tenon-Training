<template>
  <v-container fluid class="dataset-schema-panel pa-0">
    <header class="dataset-schema-panel__toolbar">
      <div class="dataset-schema-panel__context">
        <v-btn v-if="!embedded" icon="mdi-arrow-left" variant="text" size="small" @click="goBack()" />
        <h2 v-if="!embedded" class="dataset-schema-panel__standalone-title">
          {{ t('training_core.datasetGovernance.schema.title', '数据结构') }}
        </h2>
        <span class="dataset-schema-panel__meta-pill">{{ versionScopeLabel }}</span>
        <span
          v-if="schema"
          class="dataset-schema-panel__meta-pill"
          :class="schema.inferred ? 'dataset-schema-panel__meta-pill--info' : 'dataset-schema-panel__meta-pill--warn'"
        >
          {{ schema.inferred
            ? t('training_core.datasetGovernance.schema.inferred', '自动推断')
            : t('training_core.datasetGovernance.schema.manual', '手动设置') }}
        </span>
        <code v-if="schema?.schema_hash" class="dataset-schema-panel__hash" :title="schema.schema_hash">
          {{ t('training_core.datasetGovernance.schema.hash', '结构哈希') }}: {{ schema.schema_hash.slice(0, 12) }}
        </code>
      </div>
      <div v-if="canWrite" class="dataset-schema-panel__actions">
        <v-btn
          variant="outlined"
          size="small"
          rounded="lg"
          prepend-icon="mdi-auto-fix"
          :loading="inferring"
          @click="inferSchema"
        >
          {{ t('training_core.datasetGovernance.schema.infer', '自动识别结构') }}
        </v-btn>
        <v-btn
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          prepend-icon="mdi-pencil-outline"
          @click="openSetDialog"
        >
          {{ t('training_core.datasetGovernance.schema.set', '设置数据结构') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" density="compact" role="alert">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn variant="text" color="error" size="small" :disabled="loading" @click="loadSchema">
          {{ t('training_core.datasetGovernance.schema.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>
    <div v-else-if="loading" class="dataset-schema-panel__state">
      <v-progress-circular indeterminate size="22" width="2" color="primary" />
    </div>
    <div v-else-if="!schema" class="dataset-schema-panel__empty">
      <span class="dataset-schema-panel__empty-icon" aria-hidden="true">
        <v-icon icon="mdi-file-tree-outline" size="22" color="primary" />
      </span>
      <strong class="dataset-schema-panel__empty-title">{{ t('training_core.datasetGovernance.schema.empty.title', '暂无数据结构') }}</strong>
      <p class="dataset-schema-panel__empty-desc">{{ canWrite
        ? t('training_core.datasetGovernance.schema.empty.text', '点击「自动识别结构」自动分析，或手动设置')
        : t('training_core.datasetGovernance.schema.empty.readonlyText', '当前账号只有查看权限，暂无数据结构时请联系项目管理员处理') }}</p>
    </div>
    <section v-else class="dataset-schema-panel__table-shell">
      <v-data-table
        :headers="fieldHeaders"
        :items="fields"
        density="compact"
        :items-per-page="50"
        :hide-default-footer="fields.length <= 50"
        class="dataset-schema-panel__table"
      >
        <template #[`item.name`]="{ value }">
          <code class="dataset-schema-panel__field-name">{{ value }}</code>
        </template>
        <template #[`item.type`]="{ value }">
          <span class="dataset-schema-panel__type-tag">{{ value }}</span>
        </template>
        <template #[`item.nullable`]="{ value }">
          <v-icon :icon="value ? 'mdi-check-circle' : 'mdi-close-circle'" :color="value ? 'success' : 'error'" size="18" />
        </template>
      </v-data-table>
    </section>

    <DatasetSchemaEditorDialog v-model="showSetDialog" v-model:fields="editableFields" :loading="setting" :error="schemaFormError" @save="setSchema" />
  </v-container>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import DatasetSchemaEditorDialog from './components/DatasetSchemaEditorDialog.vue'
import type { DatasetSchemaField as SchemaField, DatasetSchemaRecord as DatasetSchema } from './types/datasetSchema.ts'
import { parseDatasetSchema } from './composables/datasetSchemaParsers.ts'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'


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
const { apiCall, httpClient, showSuccess, showError } = useTrainingApi()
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

const schema = ref<DatasetSchema | null>(null)
const loading = ref(false)
const loadError = ref('')
const inferring = ref(false)
const setting = ref(false)
const showSetDialog = ref(false)
const editableFields = ref<SchemaField[]>([])
const schemaFormError = ref('')
let active = true
let scopeEpoch = 0
let readSerial = 0
let refreshTimer: ReturnType<typeof setTimeout> | undefined
// 识别提交后的有界轮询参数（3s × 120 次 ≈ 6 分钟，与后端有界等待上限对齐）。
const INFER_POLL_INTERVAL_MS = 3000
const INFER_POLL_MAX_ATTEMPTS = 120
const captureScope = () => ({ dataset: datasetId.value, version: versionId.value, epoch: scopeEpoch })
const isCurrent = (scope: ReturnType<typeof captureScope>) => active && scope.epoch === scopeEpoch && scope.dataset === datasetId.value && scope.version === versionId.value
function clearRefreshTimer(): void {
  if (refreshTimer !== undefined) clearTimeout(refreshTimer)
  refreshTimer = undefined
}

const fields = computed<SchemaField[]>(() => {
  if (!schema.value) return []
  return schema.value.fields_json || []
})

const fieldHeaders = computed(() => [
  { title: t('training_core.datasetGovernance.schema.fields.name', '字段名'), key: 'name' },
  { title: t('training_core.datasetGovernance.schema.fields.type', '类型'), key: 'type' },
  { title: t('training_core.datasetGovernance.schema.fields.nullable', '可为空'), key: 'nullable' },
])

function openSetDialog(): void {
  editableFields.value = fields.value.length
    ? fields.value.map(field => ({ ...field }))
    : [{ name: '', type: 'string', nullable: true }]
  schemaFormError.value = ''
  showSetDialog.value = true
}

async function loadSchema(): Promise<void> {
  const serial = ++readSerial
  const scope = captureScope()
  if (!datasetId.value || !versionId.value) return
  loading.value = true
  loadError.value = ''
  try {
    if (!httpClient) throw new Error('Schema client unavailable')
    const data = await apiCall<unknown>(
      c => c.get<unknown>(trainingEndpoints.governance.schema(scope.dataset, scope.version)),
      { silent: true },
    )
    if (!isCurrent(scope) || serial !== readSerial) return
    schema.value = parseDatasetSchema(data, scope.version)
  } catch {
    if (!isCurrent(scope) || serial !== readSerial) return
    schema.value = null
    loadError.value = t('training_core.datasetGovernance.schema.errors.loadFailed', '数据结构加载失败，请重试')
  } finally {
    if (isCurrent(scope) && serial === readSerial) loading.value = false
  }
}

async function inferSchema(): Promise<void> {
  if (!canWrite.value || inferring.value || !datasetId.value || !versionId.value) return
  inferring.value = true
  const scope = captureScope()
  try {
    const result = await apiCall<unknown>(
      c => c.post(trainingEndpoints.governance.inferSchema(scope.dataset, scope.version)),
      { silent: true },
    )
    if (!isCurrent(scope)) return
    if (!result || typeof result !== 'object' || Array.isArray(result) || Object.keys(result).length !== 1 || !('status' in result) || result.status !== 'pending') throw new Error('Schema inference unavailable')
    showSuccess(t('training_core.datasetGovernance.messages.schemaInferSubmitted', '数据结构识别已提交'))
    clearRefreshTimer()
    // 有界轮询等待识别结果：后端 profile 未就绪时有界重排（最长约 6 分钟），
    // 前端按 3s 间隔轮询最多 120 次（6 分钟），schema 出现或加载失败即停。
    let attempts = 0
    const scheduleNext = () => {
      const scope = captureScope()
      if (!isCurrent(scope) || attempts >= INFER_POLL_MAX_ATTEMPTS) return
      refreshTimer = setTimeout(() => {
        refreshTimer = undefined
        attempts += 1
        void loadSchema().then(() => {
          if (!isCurrent(scope)) return
          const done = Boolean(schema.value?.fields_json?.length) || Boolean(loadError.value)
          if (done) return
          scheduleNext()
        })
      }, INFER_POLL_INTERVAL_MS)
    }
    scheduleNext()
  } catch {
    if (!isCurrent(scope)) return
    showError(t('training_core.datasetGovernance.schema.errors.inferFailed', '数据结构识别提交失败，请重试'))
  } finally {
    if (isCurrent(scope)) inferring.value = false
  }
}

async function setSchema(): Promise<void> {
  if (!canWrite.value || setting.value || !datasetId.value || !versionId.value) return
  const parsed = editableFields.value.map(field => ({
    ...field,
    name: field.name.trim(),
    type: field.type.trim(),
  }))
  const names = parsed.map(field => field.name)
  if (parsed.some(field => !field.name || !field.type) || new Set(names).size !== names.length) {
    schemaFormError.value = t('training_core.datasetGovernance.schema.fields.invalid', '请填写唯一的字段名和类型。')
    return
  }
  schemaFormError.value = ''
  setting.value = true
  const scope = captureScope()
  try {
    const data = await apiCall<unknown>(
      c => c.post<unknown>(trainingEndpoints.governance.setSchema(scope.dataset, scope.version), { fields_json: parsed }),
      { silent: true },
    )
    if (!isCurrent(scope)) return
    const saved = parseDatasetSchema(data, scope.version)
    if (!saved) throw new Error('Schema save unavailable')
    ++readSerial
    loading.value = false
    schema.value = saved
    showSuccess(t('training_core.datasetGovernance.messages.schemaSet', '数据结构已设置'))
    showSetDialog.value = false
  } catch {
    if (!isCurrent(scope)) return
    showError(t('training_core.datasetGovernance.schema.errors.setFailed', '数据结构保存失败，请重试'))
  } finally {
    if (isCurrent(scope)) setting.value = false
  }
}

watch(() => [datasetId.value, versionId.value], () => {
  ++scopeEpoch
  clearRefreshTimer()
  schema.value = null
  showSetDialog.value = false
  loading.value = false
  inferring.value = false
  setting.value = false
  void loadSchema()
}, { immediate: true })
onBeforeUnmount(() => {
  active = false
  ++scopeEpoch
  clearRefreshTimer()
})
</script>

<style scoped>
.dataset-schema-panel {
  display: grid;
  gap: 16px;
}

.dataset-schema-panel__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
}

.dataset-schema-panel__context {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.dataset-schema-panel__standalone-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-schema-panel__meta-pill {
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

.dataset-schema-panel__meta-pill--info {
  background: rgba(var(--v-theme-info), 0.12);
  color: rgb(var(--v-theme-info));
}

.dataset-schema-panel__meta-pill--warn {
  background: rgba(var(--v-theme-warning), 0.14);
  color: rgb(var(--v-theme-warning));
}

.dataset-schema-panel__hash {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.56);
}

.dataset-schema-panel__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.dataset-schema-panel__state,
.dataset-schema-panel__empty {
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

.dataset-schema-panel__empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
  margin-bottom: 2px;
}

.dataset-schema-panel__empty-title {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-schema-panel__empty-desc {
  margin: 0;
  max-width: 440px;
  font-size: 13px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.dataset-schema-panel__table-shell {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
}

.dataset-schema-panel__table {
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
}

.dataset-schema-panel__table :deep(th) {
  font-size: 12px !important;
  font-weight: 600 !important;
  color: rgba(var(--v-theme-on-surface), 0.65) !important;
  background: rgba(var(--v-theme-surface-variant), 0.18) !important;
}

.dataset-schema-panel__table :deep(th:first-child),
.dataset-schema-panel__table :deep(td:first-child) {
  padding-left: 16px !important;
}

.dataset-schema-panel__table :deep(th:last-child),
.dataset-schema-panel__table :deep(td:last-child) {
  padding-right: 16px !important;
}

.dataset-schema-panel__field-name {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  font-weight: 500;
}

.dataset-schema-panel__type-tag {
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
</style>
