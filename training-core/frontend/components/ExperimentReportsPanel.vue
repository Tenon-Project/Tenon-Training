<template>
  <v-card variant="outlined" class="experiment-reports-panel mt-4">
    <v-card-title class="d-flex align-center flex-wrap ga-2 py-3">
      <div class="d-flex align-center ga-2 min-width-0">
        <v-icon icon="mdi-file-document-multiple-outline" />
        <div class="min-width-0">
          <div class="d-flex align-center ga-2 flex-wrap">
            <span class="text-subtitle-1 font-weight-medium">{{ t('training_core.experimentDetail.reports.listTitle', '本实验报告') }}</span>
            <v-chip v-if="!loading && !loadError" size="x-small" variant="tonal">
              {{ t('training_core.experimentDetail.reports.count', '{count} 份', { count: items.length }) }}
            </v-chip>
          </div>
        </div>
      </div>
      <v-spacer />
      <div class="experiment-reports-panel__actions">
        <v-btn
          size="small"
          variant="text"
          prepend-icon="mdi-refresh"
          :loading="loading"
          :disabled="!projectId || !experimentId"
          @click="load"
        >
          {{ t('training_core.common.actions.refresh', '刷新') }}
        </v-btn>
        <v-btn
          size="small"
          variant="text"
          prepend-icon="mdi-open-in-new"
          :disabled="!projectId"
          @click="emit('openWorkspace')"
        >
          {{ t('training_core.experimentDetail.reports.open', '打开报告工作区') }}
        </v-btn>
        <v-btn
          v-if="currentReport && downloadUrl"
          tag="a"
          :href="downloadUrl"
          :download="downloadName"
          size="small"
          variant="tonal"
          prepend-icon="mdi-download"
        >
          {{ t('training_core.experimentDetail.reports.exportMarkdown', '导出 Markdown') }}
        </v-btn>
        <v-btn
          v-if="canWrite && currentReport"
          size="small"
          variant="text"
          color="error"
          prepend-icon="mdi-delete-outline"
          :loading="deleting"
          :disabled="loading || deleting"
          @click="deleteReport(currentReport)"
        >
          {{ t('training_core.reports.actions.delete', '删除报告') }}
        </v-btn>
        <v-btn
          v-if="canWrite"
          size="small"
          color="primary"
          variant="flat"
          prepend-icon="mdi-file-plus"
          :disabled="!projectId || !experimentId || loading"
          @click="openGenerateDialog"
        >
          {{ t('training_core.reports.generate', '生成报告') }}
        </v-btn>
      </div>
    </v-card-title>

    <v-card-text>
      <v-alert v-if="loadError" type="error" variant="tonal" class="mb-3">
        {{ loadError }}
        <template #append>
          <v-btn variant="text" size="small" :loading="loading" @click="load">
            {{ t('training_core.common.actions.retry', '重试') }}
          </v-btn>
        </template>
      </v-alert>

      <div v-if="loading && items.length === 0" class="experiment-reports-panel__loading">
        <v-progress-linear indeterminate color="primary" />
        <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
      </div>

      <div v-else-if="!loadError && items.length === 0" class="experiment-reports-panel__empty">
        <v-icon icon="mdi-file-document-outline" size="40" class="text-medium-emphasis" />
        <div class="text-subtitle-1 font-weight-medium mt-2">
          {{ t('training_core.experimentDetail.reports.emptyTitle', '还没有实验报告') }}
        </div>
        <p class="text-body-2 text-medium-emphasis mt-1 mb-0">
          {{ t('training_core.experimentDetail.reports.emptyDescription', '基于当前实验的运行记录和指标生成快照报告，可直接在此预览或导出 Markdown。') }}
        </p>
        <div class="experiment-reports-panel__empty-actions">
          <v-btn
            v-if="canWrite"
            color="primary"
            variant="flat"
            size="small"
            prepend-icon="mdi-file-plus"
            @click="openGenerateDialog"
          >
            {{ t('training_core.reports.generate', '生成报告') }}
          </v-btn>
          <v-btn
            variant="tonal"
            size="small"
            prepend-icon="mdi-open-in-new"
            @click="emit('openWorkspace')"
          >
            {{ t('training_core.experimentDetail.reports.open', '打开报告工作区') }}
          </v-btn>
        </div>
      </div>

      <template v-else-if="items.length > 0">
        <div class="experiment-reports-panel__selector" role="tablist">
          <button
            v-for="report in items"
            :key="report.id"
            type="button"
            role="tab"
            :aria-selected="currentReport?.id === report.id"
            :class="[
              'experiment-reports-panel__report-item',
              { 'experiment-reports-panel__report-item--active': currentReport?.id === report.id },
            ]"
            @click="selectReport(report.id)"
          >
            <span class="experiment-reports-panel__report-title">{{ report.title }}</span>
            <span class="experiment-reports-panel__report-meta">
              {{ formatTime(report.created_at) }} · {{ formatSize(report.size_bytes) }}
            </span>
          </button>
        </div>

        <div v-if="currentReport" class="experiment-reports-panel__preview">
          <v-alert v-if="detailError" type="error" variant="tonal" class="mb-3">
            {{ detailError }}
            <template #append>
              <v-btn variant="text" size="small" :loading="detailLoading" @click="retryDetail">
                {{ t('training_core.common.actions.retry', '重试') }}
              </v-btn>
            </template>
          </v-alert>
          <v-progress-linear v-else-if="detailLoading" indeterminate color="primary" class="mb-3" />
          <v-alert v-else-if="snapshotError" type="warning" variant="tonal" class="mb-3">
            {{ snapshotError }}
          </v-alert>
          <ExperimentReportContent
            v-else-if="currentSnapshot"
            :report="currentReport"
            :snapshot="currentSnapshot"
          />
          <div v-else class="text-body-2 text-medium-emphasis py-6 text-center">
            {{ t('training_core.reports.detailEmpty', '报告暂无可显示内容') }}
          </div>
        </div>
        <div v-else class="text-body-2 text-medium-emphasis py-6 text-center">
          {{ t('training_core.experimentDetail.reports.noPreview', '选择上方报告即可查看详细内容') }}
        </div>
      </template>
    </v-card-text>

    <ReportGenerateDialog
      v-if="canWrite"
      v-model="showGenerate"
      v-model:form="genForm"
      v-model:selected-run-ids="selectedRunIds"
      :run-options="runOptions"
      :max-point-errors="maxPointErrors"
      :generating="generating"
      :generate-error="generateError"
      :runs-error="runsError"
      :runs-loading="runsLoading"
      :has-more-runs="hasMoreRuns"
      @load-runs="loadRuns(true)"
      @submit="generate"
    />
  </v-card>
</template>

<script setup lang="ts">
import { formatDistinctRunDisplayName } from '../utils/runTracking.ts'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import ExperimentReportContent from './ExperimentReportContent.vue'
import ReportGenerateDialog from './ReportGenerateDialog.vue'
import type { ReportGenerateForm } from '../types/experimentReports.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useReportExport } from '../composables/useReportExport.ts'
import { loadReportCatalog } from '../composables/loadReportCatalog.ts'
import {
  mergeReportRuns,
  type ReportRun,
  parseReportRecord,
  parseReportSnapshot,
  type ExperimentReportRecord,
  type ReportSnapshot,
} from '../utils/experimentReport.ts'
import { sameUuid } from '../utils/uuid.ts'


const props = defineProps<{
  projectId: string
  experimentId: string
  experimentName: string
  active: boolean
  canWrite: boolean
  canReadTracking: boolean
}>()

const emit = defineEmits<{
  openWorkspace: []
}>()

const { apiCall, confirm, showError, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const loadError = ref('')
const items = ref<ExperimentReportRecord[]>([])
const currentReport = ref<ExperimentReportRecord | null>(null)
const currentSnapshot = ref<ReportSnapshot | null>(null)
const detailLoading = ref(false)
const detailError = ref('')
const snapshotError = ref('')
const deleting = ref(false)

const runsLoading = ref(false)
const runsError = ref('')
const availableRuns = ref<ReportRun[]>([])
const runsPage = ref(0)
const hasMoreRuns = ref(false)
const selectedRunIds = ref<string[]>([])
const showGenerate = ref(false)
const generating = ref(false)
const generateError = ref('')
const genForm = ref<ReportGenerateForm>({ title: '', metric_names_text: '', max_points: 200 })

const { downloadUrl, downloadName } = useReportExport(computed(() => (
  currentSnapshot.value && currentReport.value
    ? { title: currentReport.value.title, markdown: currentSnapshot.value.markdown }
    : null
)))

const maxPointErrors = computed(() => (
  Number.isInteger(genForm.value.max_points) && genForm.value.max_points >= 1 && genForm.value.max_points <= 200
    ? []
    : [t('training_core.reports.maxPointsInvalid', '曲线点数必须是 1–200 之间的整数。')]
))

const runOptions = computed(() => availableRuns.value.map(run => ({
  title: formatDistinctRunDisplayName(run, availableRuns.value, t('training_core.runList.unnamed', '未命名记录')),
  value: run.id,
  subtitle: `${statusLabel(run.status)} · ${run.framework || '—'}`,
})))

let catalogSerial = 0
let detailSerial = 0
let runsSerial = 0
let detailController: AbortController | null = null
let runsController: AbortController | null = null
let loadedScope = ''
let generationKey = ''
let generationSignature = ''
let destroyed = false

function currentScope(): string {
  return `${props.projectId}:${props.experimentId}`
}

function resetState(): void {
  catalogSerial += 1
  detailSerial += 1
  runsSerial += 1
  detailController?.abort()
  runsController?.abort()
  detailController = null
  runsController = null
  loadedScope = ''
  loading.value = false
  loadError.value = ''
  items.value = []
  currentReport.value = null
  currentSnapshot.value = null
  detailLoading.value = false
  detailError.value = ''
  snapshotError.value = ''
  deleting.value = false
  runsLoading.value = false
  runsPage.value = 0
  hasMoreRuns.value = false
  runsError.value = ''
  availableRuns.value = []
  selectedRunIds.value = []
  showGenerate.value = false
  generating.value = false
  generateError.value = ''
  generationKey = ''
  generationSignature = ''
  genForm.value = { title: '', metric_names_text: '', max_points: 200 }
}

async function load(): Promise<void> {
  const projectId = props.projectId
  const experimentId = props.experimentId
  if (!projectId || !experimentId || destroyed) return
  const serial = ++catalogSerial
  const scope = currentScope()
  loading.value = true
  loadError.value = ''
  detailError.value = ''
  try {
    const catalog = await loadReportCatalog(apiCall, projectId, experimentId)
    if (destroyed || serial !== catalogSerial || scope !== currentScope()) return
    loadedScope = scope
    const scoped = catalog.filter(item => !item.experiment_id || sameUuid(item.experiment_id, experimentId))
    items.value = scoped
    const preferred = currentReport.value && scoped.some(item => item.id === currentReport.value?.id)
      ? currentReport.value.id
      : scoped[0]?.id
    if (preferred) {
      await selectReport(preferred)
    } else {
      currentReport.value = null
      currentSnapshot.value = null
      snapshotError.value = ''
    }
  } catch {
    if (destroyed || serial !== catalogSerial || scope !== currentScope()) return
    detailSerial += 1
    items.value = []
    currentReport.value = null
    currentSnapshot.value = null
    loadError.value = t('training_core.reports.errors.loadFailed', '无法加载实验报告，请稍后重试')
  } finally {
    if (!destroyed && serial === catalogSerial && scope === currentScope()) {
      loading.value = false
    }
  }
}

async function selectReport(reportId: string): Promise<void> {
  const target = items.value.find(item => item.id === reportId)
  if (!target) return
  currentReport.value = target
  currentSnapshot.value = null
  detailError.value = ''
  snapshotError.value = ''
  await loadReportDetail(target.id)
}

async function loadReportDetail(reportId: string): Promise<void> {
  const projectId = props.projectId
  if (!projectId || destroyed) return
  detailController?.abort()
  const controller = new AbortController()
  detailController = controller
  const serial = ++detailSerial
  detailLoading.value = true
  detailError.value = ''
  snapshotError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.reports.detail(projectId, reportId), { signal: controller.signal }),
      { silent: true },
    )
    if (destroyed || serial !== detailSerial || currentReport.value?.id !== reportId) return
    const record = parseReportRecord(response)
    if (record.id !== reportId) throw new Error('Report identity mismatch')
    currentReport.value = record
    items.value = items.value.map(item => (item.id === record.id ? record : item))
    try {
      currentSnapshot.value = parseReportSnapshot(record.snapshot)
    } catch {
      currentSnapshot.value = null
      snapshotError.value = t('training_core.reportWorkspace.snapshotInvalid', '报告快照结构无法解析，请查看原始接口内容或稍后重试。')
    }
  } catch {
    if (destroyed || serial !== detailSerial) return
    currentSnapshot.value = null
    detailError.value = t('training_core.reports.errors.detailLoadFailed', '无法加载报告内容，请重试')
  } finally {
    if (!destroyed && serial === detailSerial) detailLoading.value = false
  }
}

async function retryDetail(): Promise<void> {
  if (currentReport.value) await loadReportDetail(currentReport.value.id)
}

async function loadRuns(append = false): Promise<void> {
  if (append && runsLoading.value) return
  const page = append ? runsPage.value + 1 : 1
  if (!props.canReadTracking || !props.projectId || destroyed) {
    availableRuns.value = []
    runsError.value = ''
    return
  }
  runsController?.abort()
  const controller = new AbortController()
  runsController = controller
  const serial = ++runsSerial
  const experimentId = props.experimentId
  runsLoading.value = true
  runsError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.tracking.runs(props.projectId, {
        limit: 200, offset: (page - 1) * 200, experiment_id: experimentId,
      }), { signal: controller.signal }),
      { silent: true },
    )
    if (destroyed || serial !== runsSerial) return
    if (!isRecord(response) || !Array.isArray(response.list)) {
      throw new Error('Training run list response unavailable')
    }
    availableRuns.value = mergeReportRuns(append ? availableRuns.value : [], response.list, experimentId)
    runsPage.value = page
    hasMoreRuns.value = typeof response.maxPage === 'number' && response.maxPage > page
  } catch {
    if (destroyed || serial !== runsSerial) return
    if (!append) {
      availableRuns.value = []
      runsPage.value = 0
      hasMoreRuns.value = false
    }
    runsError.value = t('training_core.reports.errors.runsLoadFailed', '无法加载可对比的运行，请稍后重试')
  } finally {
    if (!destroyed && serial === runsSerial) runsLoading.value = false
  }
}

function openGenerateDialog(): void {
  if (!props.canWrite) return
  generateError.value = ''
  generationKey = ''
  generationSignature = ''
  if (!genForm.value.title.trim()) {
    const base = props.experimentName.trim()
    const suffix = t('training_core.experimentDetail.reports.title', '实验报告')
    genForm.value = {
      ...genForm.value,
      title: base ? `${base} - ${suffix}` : suffix,
    }
  }
  showGenerate.value = true
  if (props.canReadTracking && availableRuns.value.length === 0 && !runsLoading.value) {
    void loadRuns()
  }
}

async function generate(): Promise<void> {
  if (!props.canWrite || generating.value || !genForm.value.title.trim() || maxPointErrors.value.length > 0) return
  const projectId = props.projectId
  const experimentId = props.experimentId
  if (!projectId || !experimentId) return
  generating.value = true
  generateError.value = ''
  try {
    const metricNames = genForm.value.metric_names_text.split(',').map(value => value.trim()).filter(Boolean)
    const payload = {
      title: genForm.value.title.trim(),
      experiment_id: experimentId,
      run_ids: selectedRunIds.value.length > 0 ? selectedRunIds.value : undefined,
      metric_names: metricNames.length > 0 ? metricNames : undefined,
      max_points: genForm.value.max_points,
    }
    const signature = JSON.stringify(payload)
    if (!generationKey || signature !== generationSignature) {
      generationKey = createIdempotencyKey()
      generationSignature = signature
    }
    const response = await apiCall<unknown>(client => client.post(
      trainingEndpoints.reports.generate(projectId),
      payload,
      { headers: { 'Idempotency-Key': generationKey } },
    ), { silent: true })
    if (destroyed || projectId !== props.projectId || experimentId !== props.experimentId) return
    const created = parseReportRecord(response)
    showGenerate.value = false
    genForm.value = { title: '', metric_names_text: '', max_points: 200 }
    selectedRunIds.value = []
    generationKey = ''
    generationSignature = ''
    await load()
    if (items.value.some(item => item.id === created.id)) await selectReport(created.id)
  } catch {
    if (!destroyed) generateError.value = t('training_core.reports.errors.generateFailed', '生成报告失败，请重试')
  } finally {
    if (!destroyed) generating.value = false
  }
}

async function deleteReport(report: ExperimentReportRecord): Promise<void> {
  if (!props.canWrite || deleting.value || !props.projectId) return
  const approved = await confirm(
    t('training_core.reports.confirmDeleteTitle', '删除实验报告'),
    t('training_core.reports.confirmDelete', '删除后报告内容将无法恢复，是否继续？'),
    'warning',
  )
  if (!approved || destroyed) return
  const projectId = props.projectId
  deleting.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.reports.delete(projectId, report.id), {}), { silent: true })
    if (destroyed || projectId !== props.projectId) return
    showSuccess(t('training_core.experimentDetail.reports.deleted', '报告已删除'))
    if (currentReport.value?.id === report.id) {
      currentReport.value = null
      currentSnapshot.value = null
    }
    await load()
  } catch {
    if (!destroyed) showError(t('training_core.reports.errors.deleteFailed', '删除报告失败，请重试'))
  } finally {
    if (!destroyed) deleting.value = false
  }
}

function formatSize(bytes: number): string {
  if (!bytes) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1048576).toFixed(1)} MB`
}

function formatTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString(undefined, {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function statusLabel(status: string): string {
  const known: Record<string, { key: string; fallback: string }> = {
    running: { key: 'running', fallback: '运行中' },
    finished: { key: 'finished', fallback: '已完成' },
    completed: { key: 'completed', fallback: '已完成' },
    failed: { key: 'failed', fallback: '失败' },
    cancelled: { key: 'cancelled', fallback: '已取消' },
    killed: { key: 'killed', fallback: '已终止' },
  }
  const entry = known[status]
  return entry ? t(`training_core.runList.statuses.${entry.key}`, entry.fallback) : t('training_core.runList.statuses.unknown', '未知状态')
}

function createIdempotencyKey(): string {
  return `training-exp-report-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

watch(() => props.canReadTracking, allowed => {
  if (allowed) {
    if (showGenerate.value) void loadRuns()
    return
  }
  runsController?.abort()
  ++runsSerial
  runsPage.value = 0
  hasMoreRuns.value = false
  availableRuns.value = []
  selectedRunIds.value = []
  runsLoading.value = false
  runsError.value = ''
}, { flush: 'sync' })

watch(
  [() => props.projectId, () => props.experimentId],
  () => {
    resetState()
    if (props.active && props.projectId && props.experimentId) {
      void load()
    }
  },
  { flush: 'sync' },
)

watch(
  () => props.active,
  isActive => {
    if (isActive && props.projectId && props.experimentId && loadedScope !== currentScope() && !loading.value) {
      void load()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  destroyed = true
  resetState()
})
defineExpose({ refresh: () => load() })
</script>

<style scoped>
.experiment-reports-panel__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.experiment-reports-panel__loading {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 20px 0;
}

.experiment-reports-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 40px 20px;
  border: 1px dashed rgba(var(--v-border-color), 0.3);
  border-radius: 8px;
  text-align: center;
}

.experiment-reports-panel__empty p {
  max-width: 480px;
}

.experiment-reports-panel__empty-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin-top: 16px;
}

.experiment-reports-panel__selector {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 16px;
  padding-bottom: 12px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}

.experiment-reports-panel__report-item {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 180px;
  max-width: 300px;
  padding: 8px 12px;
  border: 1px solid rgba(var(--v-border-color), 0.24);
  border-radius: 8px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  text-align: start;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.experiment-reports-panel__report-item:hover {
  border-color: rgba(var(--v-theme-primary), 0.5);
  background: rgba(var(--v-theme-primary), 0.04);
}

.experiment-reports-panel__report-item--active {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.08);
}

.experiment-reports-panel__report-title {
  width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 0.875rem;
  font-weight: 600;
}

.experiment-reports-panel__report-meta {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.experiment-reports-panel__preview {
  min-width: 0;
}
</style>
