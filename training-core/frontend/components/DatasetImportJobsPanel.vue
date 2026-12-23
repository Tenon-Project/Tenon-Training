<template>
  <div v-if="(!cardsOnly && (jobs.length || loading)) || (cardsOnly && loadError)" class="import-jobs">
    <header v-if="!cardsOnly" class="import-jobs__header">
      <div class="import-jobs__title-wrap">
        <v-icon size="18" color="primary">mdi-cloud-download-outline</v-icon>
        <h3 class="import-jobs__title">{{ t('training_core.datasetList.importJobs.title', '导入任务') }}</h3>
        <span class="import-jobs__pill">{{ jobs.length }}</span>
      </div>
      <v-btn
        size="small"
        variant="text"
        :loading="loading"
        prepend-icon="mdi-refresh"
        @click="load"
      >{{ t('training_core.common.actions.refresh', '刷新') }}</v-btn>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" density="compact">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn size="small" variant="text" color="error" :loading="loading" @click="load">
          {{ t('training_core.datasetDetail.errors.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>

    <div v-if="!cardsOnly && loading && !jobs.length" class="import-jobs__empty">
      <v-progress-circular indeterminate size="22" width="2" color="primary" />
      <span>{{ t('training_core.common.loading', '加载中…') }}</span>
    </div>

    <div v-else-if="!cardsOnly" class="import-jobs__grid">
      <article
        v-for="job in jobs"
        :key="job.id"
        class="import-card"
        :class="`import-card--${job.state}`"
      >
        <header class="import-card__head">
          <span class="import-card__logo">
            <ProviderLogo :provider="providerKey(job.provider)" :size="20" />
          </span>
          <div class="import-card__identity">
            <span class="import-card__repo" :title="job.repo_id">{{ job.repo_id }}</span>
            <span class="import-card__subline">
              <span class="import-card__status">
                <span :class="['status-dot', `status-dot--${job.state}`]" aria-hidden="true"></span>
                {{ stateLabel(job.state) }}
              </span>
              <span aria-hidden="true">·</span>
              <span class="import-card__branch">
                <v-icon size="12">mdi-source-branch</v-icon>
                {{ job.revision || 'main' }}
              </span>
            </span>
          </div>
        </header>

        <div class="import-card__metrics">
          <span class="import-card__metric">
            {{ t('training_core.datasetList.importJobs.progress', '{done} / {total} 个文件', {
              done: job.processed_files, total: job.total_files,
            }) }}
          </span>
          <span class="import-card__dot" aria-hidden="true">·</span>
          <span class="import-card__metric">{{ formatSize(job.total_bytes) }}</span>
        </div>

        <div class="import-card__bar">
          <v-progress-linear
            :model-value="progressPercent(job)"
            :color="stateColor(job.state)"
            :height="5"
            rounded
          />
          <span class="import-card__percent">{{ progressPercent(job) }}%</span>
        </div>

        <p v-if="job.resolved_revision" class="import-card__commit">
          <v-icon size="12">mdi-source-commit</v-icon>
          <code>{{ job.resolved_revision.slice(0, 12) }}</code>
        </p>

        <p v-if="job.stalled" class="import-card__error">
          {{ t('training_core.datasetList.import.errors.stalled', '导入长时间没有进展。可以使用相同的来源和名称重新提交。') }}
        </p>
        <p v-else-if="job.error_message" class="import-card__error">{{ job.error_message }}</p>

        <footer class="import-card__foot">
          <div v-if="canWrite && (isActive(job.state) || job.stalled || job.state === 'failed' || job.state === 'cancelled')" class="d-flex align-center ga-1">
            <v-btn
              v-if="job.stalled || job.state === 'failed' || job.state === 'cancelled'"
              size="x-small"
              variant="text"
              color="primary"
              prepend-icon="mdi-refresh"
              :loading="resubmittingId === job.id"
              :disabled="Boolean(cancellingId || resubmittingId)"
              data-test="import-job-resubmit"
              @click="resubmit(job)"
            >{{ t('training_core.datasetList.importJobs.resubmit', '重新提交') }}</v-btn>
            <v-btn
              v-if="isActive(job.state)"
              size="x-small"
              variant="text"
              color="error"
              prepend-icon="mdi-close"
              :loading="cancellingId === job.id"
              :disabled="Boolean(cancellingId || resubmittingId)"
              @click="cancel(job)"
            >{{ t('training_core.datasetList.importJobs.cancel', '取消') }}</v-btn>
          </div>
          <span v-else-if="job.state === 'completed' && job.dataset_id" class="import-card__done">
            <v-icon size="13" color="success">mdi-check-circle-outline</v-icon>
            {{ t('training_core.datasetList.importJobs.intoDataset', '已生成数据集') }}
          </span>
          <span v-else class="import-card__placeholder" />
        </footer>
      </article>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useTrainingApi, trainingApiErrorMessage } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import type { DatasetImportCardItem } from '../utils/importComponents.ts'
import ProviderLogo from './ProviderLogo.vue'
import { useTrainingPolling } from '../composables/useTrainingPolling.ts'

interface ImportJob {
  id: string
  provider: string
  repo_id: string
  revision: string
  resolved_revision?: string
  state: string
  total_files: number
  processed_files: number
  total_bytes: number
  target_dataset_id?: string
  bootstrap_main?: boolean
  target_branch_id?: string
  source_version_id?: string
  dataset_version_id?: string
  result_status?: string
  result_message?: string
  dataset_id?: string
  dataset_name?: string
  version_label?: string
  updated_at?: string
  created_at?: string
  error_message?: string
  stalled?: boolean
  dismissed?: boolean
  card_cancelled?: boolean
  superseded_by_id?: string
}

const props = defineProps<{ projectId: string; canWrite: boolean; cardsOnly?: boolean; submittedJobId?: string }>()
const emit = defineEmits<{ importCards: [cards: DatasetImportCardItem[], projectId: string]; completed: [] }>()

const { t } = useTrainingI18n()
const { apiCall, showInfo } = useTrainingApi()
const jobs = ref<ImportJob[]>([])
const loading = ref(false)
const loadError = ref('')
const cancellingId = ref('')
const resubmittingId = ref('')
let request: AbortController | undefined
const polling = useTrainingPolling(load)

const tracked = new Set<string>(props.submittedJobId ? [props.submittedJobId] : [])
watch(() => props.submittedJobId, id => { if (id) tracked.add(id) })
const completed = new Set<string>()
function emitCards() {
  if (!props.cardsOnly) return
  let changed = false
  for (const job of jobs.value) {
    if (isActive(job.state)) { tracked.add(job.id); completed.delete(job.id) }
    else if (job.state === 'completed' && tracked.delete(job.id)) {
      completed.add(job.id); changed = true
      if (job.result_status === 'no_change') showInfo(job.result_message || t('training_core.datasetDetail.importSource.noChange', '源数据未变化，保留原版本'))
    }
  }
  const cards: DatasetImportCardItem[] = jobs.value.filter(job => !job.dismissed && !job.superseded_by_id && (job.state !== 'completed' || completed.has(job.id))).map(job => ({
    id: job.id, name: job.dataset_name || job.repo_id.split('/').pop() || job.repo_id,
    version: job.version_label || (job.dataset_name ? t('training_core.datasetList.importJobs.autoVersion', '自动版本') : ''),
    provider: providerKey(job.provider) === 'hf' ? 'Hugging Face' : 'ModelScope',
    status: job.stalled || job.state === 'failed' || job.state === 'cancelled' ? 'failed' : job.state === 'completed' ? 'completed' : 'active',
    stage: job.card_cancelled ? stateLabel('cancelled') : job.stalled ? t('training_core.datasetList.importJobs.stalled', '导入停滞') :
      job.state === 'running' && job.total_files > 0 && job.processed_files >= job.total_files
        ? t('training_core.datasetList.importJobs.finalizing', '正在保存') : stateLabel(job.state),
    progress: job.state === 'running' && !job.total_files ? null : progressPercent(job),
    datasetId: job.dataset_id || job.target_dataset_id, versionId: job.dataset_version_id, targetDatasetId: job.target_dataset_id,
    datasetUrl: job.target_dataset_id ? `/plugins/training-core/datasets/${encodeURIComponent(job.target_dataset_id)}?projectId=${encodeURIComponent(props.projectId)}` : undefined, updatedAt: job.updated_at || job.created_at,
    error: job.stalled ? t('training_core.datasetList.import.errors.stalled', '导入长时间没有进展，请重新提交。') : job.error_message,
    retry: props.canWrite && (job.state === 'failed' || job.state === 'cancelled') ? () => resubmit(job, true) : undefined,
    edit: props.canWrite && (job.state === 'failed' || job.state === 'cancelled') ? { provider: job.provider, runId: job.id, parameters: { repo_id: job.repo_id, revision: job.revision, dataset_name: job.dataset_name || job.repo_id.split('/').pop() || '', version_label: job.version_label || '' }, ...(job.target_dataset_id && job.source_version_id ? { target: { datasetId: job.target_dataset_id, versionId: job.source_version_id, branchId: job.target_branch_id || '', ...((job.bootstrap_main || !job.target_branch_id) ? { branchName: 'main', bootstrapMain: true } : {}) }, replaceRun: true } : {}) } : undefined,
    cancel: props.canWrite && (isActive(job.state) || job.state === 'failed' && !job.card_cancelled) ? () => cancel(job, true) : undefined,
    dismiss: props.canWrite && (job.state === 'cancelled' || job.card_cancelled) ? () => dismiss(job) : undefined,
    busy: Boolean(cancellingId.value || resubmittingId.value),
  }))
  emit('importCards', cards, props.projectId)
  if (changed) emit('completed')
}
watch([jobs, cancellingId, resubmittingId, () => props.canWrite], emitCards)
const ACTIVE_STATES = new Set(['queued', 'running'])

function isActive(state: string): boolean {
  return ACTIVE_STATES.has(state)
}

function providerKey(provider: string): 'hf' | 'modelscope' {
  return provider === 'modelscope' ? 'modelscope' : 'hf'
}

function stateLabel(state: string): string {
  if (state === 'completed') return t('training_core.datasetList.importJobs.states.completed', '已完成')
  if (state === 'failed') return t('training_core.datasetList.importJobs.states.failed', '失败')
  if (state === 'cancelled') return t('training_core.datasetList.importJobs.states.cancelled', '已取消')
  if (state === 'running') return t('training_core.datasetList.importJobs.states.running', '下载中')
  return t('training_core.datasetList.importJobs.states.queued', '排队中')
}

function stateColor(state: string): string {
  if (state === 'completed') return 'success'
  if (state === 'failed') return 'error'
  if (state === 'cancelled') return 'warning'
  return 'primary'
}

function progressPercent(job: ImportJob): number {
  const total = Number(job.total_files) || 0
  if (total <= 0) return job.state === 'completed' ? 100 : 0
  return Math.min(100, Math.round((Number(job.processed_files) || 0) / total * 100))
}

function formatSize(bytes: number | undefined): string {
  const value = Number(bytes) || 0
  if (value <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let index = 0
  let size = value
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024
    index += 1
  }
  return `${size >= 10 || index === 0 ? Math.round(size) : size.toFixed(1)} ${units[index]}`
}

async function load(): Promise<void> {
  const projectId = props.projectId
  if (!projectId) return
  request?.abort()
  const controller = new AbortController()
  request = controller
  loading.value = true
  loadError.value = ''
  try {
    const response = await apiCall<{ list?: ImportJob[] }>(
      client => client.get(trainingEndpoints.datasets.datasetImports(projectId), { signal: controller.signal }),
      { silent: true },
    )
    if (!controller.signal.aborted) jobs.value = Array.isArray(response?.list) ? response.list : []
  } catch {
    if (!controller.signal.aborted) loadError.value = t('training_core.datasetList.importJobs.loadFailed', '导入任务加载失败')
  } finally {
    if (!controller.signal.aborted) {
      loading.value = false
      polling.schedule(Boolean(loadError.value) || jobs.value.some(job => isActive(job.state) && !job.stalled))
    }
  }
}

async function cancel(job: ImportJob, propagate = false): Promise<void> {
  if (!props.canWrite || cancellingId.value || resubmittingId.value) return
  const projectId = props.projectId
  cancellingId.value = job.id
  try {
    await apiCall(client => client.post(
      trainingEndpoints.datasets.cancelDatasetImport(projectId, job.id), {},
    ), { silent: true })
    if (projectId === props.projectId) await load()
  } catch (error) {
    if (propagate) throw error
    if (projectId === props.projectId) loadError.value = t('training_core.datasetList.importJobs.cancelFailed', '取消失败，请重试')
  } finally {
    cancellingId.value = ''
  }
}

async function resubmit(job: ImportJob, propagate = false): Promise<void> {
  if (!props.canWrite || resubmittingId.value || cancellingId.value) return
  const projectId = props.projectId
  resubmittingId.value = job.id
  loadError.value = ''
  try {
    await apiCall(client => client.post(
      trainingEndpoints.datasets.resubmitDatasetImport(projectId, job.id),
      {},
    ), { silent: true })
    if (projectId === props.projectId) await load()
  } catch (error) {
    if (propagate) throw error
    if (projectId === props.projectId) {
      loadError.value = trainingApiErrorMessage(
        error, t('training_core.datasetList.importJobs.resubmitFailed', '重新提交失败，请重试'),
      )
    }
  } finally {
    resubmittingId.value = ''
  }
}

async function dismiss(job: ImportJob, pid = props.projectId) {
  await apiCall(client => client.post(trainingEndpoints.datasets.dismissDatasetImport(pid, job.id), {}), { silent: true })
  if (pid === props.projectId) await load()
}

watch(() => props.projectId, () => {
  request?.abort()
  polling.cancel()
  polling.reset()
  tracked.clear()
  completed.clear()
  jobs.value = []
  loading.value = false
  loadError.value = ''
  void load()
}, { flush: 'sync' })

onMounted(() => { void load() })
onBeforeUnmount(() => request?.abort())

defineExpose({ refresh: load })
</script>

<style scoped>
.import-jobs { display: flex; flex-direction: column; gap: 12px; }
.import-jobs__header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.import-jobs__title-wrap { display: flex; align-items: center; gap: 8px; }
.import-jobs__title { margin: 0; font-size: 0.95rem; font-weight: 600; }
.import-jobs__pill {
  padding: 0 7px;
  border-radius: 999px;
  font-size: 0.72rem;
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}
.import-jobs__empty {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 14px 4px;
  opacity: 0.75;
  font-size: 0.86rem;
}
.import-jobs__grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
}

.import-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}
.import-card--failed { border-color: rgba(var(--v-theme-error), 0.35); }

.import-card__head { display: flex; align-items: flex-start; gap: 10px; min-width: 0; }
.import-card__logo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.5);
}
.import-card__identity { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.import-card__repo {
  font-size: 0.88rem;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.import-card__subline {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 0.74rem;
  opacity: 0.78;
  flex-wrap: wrap;
}
.import-card__status { display: inline-flex; align-items: center; gap: 5px; }
.import-card__branch { display: inline-flex; align-items: center; gap: 3px; }

.status-dot { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.status-dot--running,
.status-dot--queued { background: rgb(var(--v-theme-primary)); }
.status-dot--completed { background: rgb(var(--v-theme-success)); }
.status-dot--failed { background: rgb(var(--v-theme-error)); }
.status-dot--cancelled { background: rgb(var(--v-theme-warning)); }

.import-card__metrics {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 0.78rem;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.72);
}
.import-card__bar { display: flex; align-items: center; gap: 8px; }
.import-card__bar :deep(.v-progress-linear) { flex: 1 1 auto; }
.import-card__percent {
  font-size: 0.72rem;
  font-variant-numeric: tabular-nums;
  opacity: 0.72;
  min-width: 34px;
  text-align: right;
}
.import-card__commit {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 0;
  font-size: 0.72rem;
  opacity: 0.66;
}
.import-card__error {
  margin: 0;
  font-size: 0.74rem;
  color: rgb(var(--v-theme-error));
  overflow-wrap: anywhere;
}
.import-card__foot { display: flex; align-items: center; justify-content: flex-end; min-height: 26px; }
.import-card__done {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 0.74rem;
  opacity: 0.8;
}
</style>
