<template>
  <v-container fluid class="training-run-detail" :class="props.embedded ? 'sm-detail-panel sm-detail-panel--scrollable pa-0' : 'pa-4'">
    <div v-if="props.embedded" class="sm-detail-panel__header">
      <div class="sm-detail-panel__heading training-run-detail__heading">
        <div class="training-run-detail__title-row">
          <PluginExpandableTitle
            :title="detailTitle"
            :reset-key="props.runId"
            collapsible
            :expand-label="t('training_core.sheet.expandTitle')"
            :collapse-label="t('training_core.sheet.collapseTitle')"
          />
          <v-chip v-if="hasRun" size="small" :color="statusColor(run.status)" variant="tonal">
            {{ statusLabel(run.status) }}
          </v-chip>
        </div>
      </div>
      <div class="sm-detail-panel__tools">
        <v-btn
          icon="mdi-refresh"
          variant="text"
          :loading="loading"
          :aria-label="t('training_core.runDetail.actions.refresh', '刷新')"
          :title="t('training_core.runDetail.actions.refresh', '刷新')"
          @click="() => void load()"
        />
        <v-btn
          icon="mdi-close"
          variant="text"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          :title="t('training_core.common.actions.close', '关闭')"
          @click="goBack"
        />
      </div>
    </div>

    <header v-else class="sm-page-header training-run-detail__header">
      <div class="sm-page-header__row">
        <div class="sm-row-actions">
          <v-btn
            class="training-run-detail__icon-btn"
            icon="mdi-arrow-left"
            color="default"
            variant="text"
            density="comfortable"
            rounded="lg"
            :aria-label="t('training_core.runDetail.actions.back', '返回')"
            :title="t('training_core.runDetail.actions.back', '返回')"
            @click="goBack"
          />
        </div>
        <div class="sm-page-header__identity">
          <div class="training-run-detail__title-row">
            <PluginExpandableTitle
              page-title
              :title="detailTitle"
              :reset-key="props.runId"
              collapsible
              :expand-label="t('training_core.sheet.expandTitle')"
              :collapse-label="t('training_core.sheet.collapseTitle')"
            />
            <v-chip v-if="hasRun" size="small" :color="statusColor(run.status)" variant="tonal">
              {{ statusLabel(run.status) }}
            </v-chip>
          </div>
        </div>
        <div class="sm-page-header__tools sm-row-actions">
          <v-btn
            class="training-run-detail__refresh-btn"
            variant="tonal"
            size="small"
            rounded="lg"
            prepend-icon="mdi-refresh"
            :loading="loading"
            :aria-label="t('training_core.runDetail.actions.refresh', '刷新')"
            @click="() => void load()"
          >
            {{ t('training_core.runDetail.actions.refresh', '刷新') }}
          </v-btn>
        </div>
      </div>
    </header>

    <div :class="{ 'sm-detail-panel__body': props.embedded }">
      <v-alert v-if="loadError" type="error" variant="tonal" role="alert">
        <span>{{ loadError }}</span>
        <template #append>
          <v-btn variant="text" size="small" :loading="loading" @click="() => void load()">
            {{ t('training_core.common.actions.retry', '重试') }}
          </v-btn>
        </template>
      </v-alert>
      <div v-else-if="loading && !hasRun" class="training-run-detail__loading" role="status">
        <v-progress-linear indeterminate color="primary" class="training-run-detail__loading-bar" />
        <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
      </div>

      <template v-else-if="hasRun">
        <div class="training-run-detail__layout">
          <div class="training-run-detail__main">
            <v-card variant="outlined" class="training-run-detail__card">
              <v-card-title class="training-run-detail__card-head">
                <v-icon icon="mdi-chart-line" size="18" class="training-run-detail__card-icon" />
                <span>{{ t('training_core.runDetail.tabs.metrics', '指标') }}</span>
              </v-card-title>
              <v-card-text class="training-run-detail__card-body">
                <RunMetricPanel :run-id="runId" />
              </v-card-text>
            </v-card>

            <v-card variant="outlined" class="training-run-detail__card">
              <v-card-title class="training-run-detail__card-head">
                <v-icon icon="mdi-tune-variant" size="18" class="training-run-detail__card-icon" />
                <span>{{ t('training_core.runDetail.tabs.params', '参数与标签') }}</span>
              </v-card-title>
              <v-card-text class="training-run-detail__card-body">
                <div class="training-run-detail__params-grid">
                  <section class="training-run-detail__group">
                    <h3 class="training-run-detail__group-title">{{ t('training_core.runDetail.params', '参数') }}</h3>
                    <div v-if="run.params.length" class="training-run-detail__param-list">
                      <div v-for="p in run.params" :key="p.key" class="training-run-detail__param-row">
                        <span class="training-run-detail__param-key font-mono">{{ p.key }}</span>
                        <span class="training-run-detail__param-value font-mono">{{ p.value }}</span>
                      </div>
                    </div>
                    <p v-else class="training-run-detail__empty">{{ t('training_core.runDetail.noParams', '暂无参数') }}</p>
                  </section>
                  <section class="training-run-detail__group">
                    <h3 class="training-run-detail__group-title">{{ t('training_core.runDetail.tags', '标签') }}</h3>
                    <div v-if="run.tags.length" class="training-run-detail__tag-list">
                      <v-chip v-for="tag in run.tags" :key="tag.key" size="small" variant="tonal">
                        {{ tag.key }}={{ tag.value }}
                      </v-chip>
                    </div>
                    <p v-else class="training-run-detail__empty">{{ t('training_core.runDetail.noTags', '暂无标签') }}</p>
                  </section>
                </div>
              </v-card-text>
            </v-card>
          </div>

          <aside class="training-run-detail__side">
            <v-card variant="outlined" class="training-run-detail__card">
              <v-card-title class="training-run-detail__card-head">
                <v-icon icon="mdi-information-outline" size="18" class="training-run-detail__card-icon" />
                <span>{{ t('training_core.runDetail.meta', '元数据') }}</span>
              </v-card-title>
              <v-card-text class="training-run-detail__card-body">
                <dl class="training-run-detail__meta-grid">
                  <div class="training-run-detail__meta-item">
                    <dt>{{ t('training_core.runDetail.source', '来源') }}</dt>
                    <dd>{{ sourceLabel(run.source) }}</dd>
                  </div>
                  <div class="training-run-detail__meta-item">
                    <dt>{{ t('training_core.runDetail.framework', '框架') }}</dt>
                    <dd>{{ run.framework || '-' }}</dd>
                  </div>
                  <div class="training-run-detail__meta-item">
                    <dt>{{ t('training_core.runDetail.startedAt', '开始时间') }}</dt>
                    <dd class="training-run-detail__time">{{ formatTime(run.started_at) || '-' }}</dd>
                  </div>
                  <div class="training-run-detail__meta-item">
                    <dt>{{ t('training_core.runDetail.endedAt', '结束时间') }}</dt>
                    <dd class="training-run-detail__time">{{ formatTime(run.ended_at) || '-' }}</dd>
                  </div>
                  <div v-if="run.job" class="training-run-detail__meta-item">
                    <dt>{{ t('training_core.runDetail.job', '关联任务') }}</dt>
                    <dd>
                      <v-btn
                        variant="text"
                        color="primary"
                        size="small"
                        density="compact"
                        class="training-run-detail__job-link"
                        :disabled="!canReadJob"
                        :to="canReadJob ? `/plugins/training-core/jobs/${run.job.id}` : undefined"
                        :title="linkedJobName"
                      >
                        <span>{{ linkedJobName }}</span>
                      </v-btn>
                    </dd>
                  </div>
                  <div v-if="run.attempt" class="training-run-detail__meta-item">
                    <dt>{{ t('training_core.runDetail.attempt', '执行尝试') }}</dt>
                    <dd>
                      <div>
                        {{ t('training_core.runDetail.attemptSummary', '第 {attempt} 次 · {runner} · {state}', { attempt: run.attempt.attempt_no, runner: runnerKindLabel(run.attempt.runner_kind), state: statusLabel(run.attempt.state) }) }}
                      </div>
                      <div v-if="run.attempt.exit_code !== null" class="text-caption text-medium-emphasis">
                        {{ t('training_core.runDetail.exitCode', '退出码：{code}', { code: run.attempt.exit_code }) }}
                      </div>
                    </dd>
                  </div>
                </dl>
              </v-card-text>
            </v-card>

            <v-card variant="outlined" class="training-run-detail__card">
              <section class="training-run-detail__resource-section">
                <v-card-title class="training-run-detail__card-head">
                  <v-icon icon="mdi-package-variant-closed" size="18" class="training-run-detail__card-icon" />
                  <span>{{ t('training_core.runDetail.tabs.artifacts', '产物') }}</span>
                </v-card-title>
                <v-card-text class="training-run-detail__card-body">
                  <div v-if="run.artifact_refs.length" class="training-run-detail__resource-list">
                    <div v-for="a in run.artifact_refs" :key="a.artifact_id" class="training-run-detail__resource-item">
                      <v-icon size="small" class="training-run-detail__resource-icon" :icon="artifactIcon(a.kind)" />
                      <div class="training-run-detail__resource-copy">
                        <div class="training-run-detail__resource-name">
                          {{ a.artifact?.name || a.logical_path || t('training_core.runDetail.artifact', '未命名产物') }}
                        </div>
                        <div class="training-run-detail__resource-meta">
                          {{ artifactKindLabel(a.kind) }} · {{ formatBytes(a.artifact?.size_bytes) }}
                        </div>
                      </div>
                    </div>
                  </div>
                  <p v-else class="training-run-detail__empty">{{ t('training_core.runDetail.noArtifacts', '未关联产物') }}</p>
                </v-card-text>
              </section>
              <section class="training-run-detail__resource-section">
                <v-card-title class="training-run-detail__card-head">
                  <v-icon icon="mdi-database-outline" size="18" class="training-run-detail__card-icon" />
                  <span>{{ t('training_core.runDetail.tabs.datasets', '输入数据集') }}</span>
                </v-card-title>
                <v-card-text class="training-run-detail__card-body">
                  <div v-if="run.input_datasets.length" class="training-run-detail__resource-list">
                    <div v-for="d in run.input_datasets" :key="`${d.dataset_version_id}-${d.role}`" class="training-run-detail__resource-item">
                      <v-icon size="small" class="training-run-detail__resource-icon" icon="mdi-database-outline" />
                      <div class="training-run-detail__resource-copy">
                        <div class="training-run-detail__resource-name">
                          <v-chip size="x-small" variant="tonal" class="mr-1">{{ datasetRoleLabel(d.role) }}</v-chip>
                          <router-link
                            v-if="d.dataset_id && canReadDataset"
                            :to="{ path: `/plugins/training-core/datasets/${d.dataset_id}/resources`, query: { projectId: run.project_id, versionId: d.dataset_version_id } }"
                            class="text-primary text-decoration-none"
                            :title="d.dataset_name || d.dataset_version_id"
                          >
                            {{ d.dataset_name || t('training_core.runDetail.datasetVersion', '数据集版本') }}
                          </router-link>
                          <span v-else>{{ d.dataset_name || t('training_core.runDetail.datasetVersion', '数据集版本') }}</span>
                        </div>
                        <div class="training-run-detail__resource-meta">
                          {{ d.version || d.dataset_version_id }}<span v-if="d.slice_ref"> · {{ d.slice_ref }}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                  <p v-else class="training-run-detail__empty">{{ t('training_core.runDetail.noInputDatasets', '未关联输入数据集') }}</p>
                </v-card-text>
              </section>
            </v-card>
          </aside>
        </div>

        <div
          class="training-run-detail__panels"
          :class="{ 'training-run-detail__panels--split': canReadTensorBoard }"
        >
          <UnifiedTimelinePanel
            :project-id="run.project_id"
            :run-id="runId"
          />
          <TensorBoardSessionsPanel
            v-if="canReadTensorBoard"
            :project-id="run.project_id"
            :run-id="runId"
            :job-id="run.job?.id"
            :can-manage="canManageTensorBoard"
          />
        </div>
      </template>
    </div>
  </v-container>
</template>

<script setup lang="ts">
import { formatRunDisplayName, type RunDisplayIdentity } from './utils/runTracking.ts'
import { computed, onMounted, ref, watch } from 'vue'
import { PluginExpandableTitle } from '@tenon/plugin-ui'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import RunMetricPanel from './RunMetricPanel.vue'
import UnifiedTimelinePanel from './UnifiedTimelinePanel.vue'
import TensorBoardSessionsPanel from './TensorBoardSessionsPanel.vue'

interface RunParam { key: string; value: string; value_type: string; source: string }
interface RunTag { key: string; value: string }
interface RunMetricSummary {
  name: string
  rank: number
  sample_count: number
  min_step: number
  max_step: number
  last_step: number
  last_value: string
  source: string
}
interface RunArtifactRef {
  artifact_id: string
  kind: string
  logical_path: string
  metadata?: Record<string, unknown>
  source?: string
  artifact?: { name: string; object_key?: string; size_bytes: number; sha256: string; content_type: string; artifact_type: string; created_at?: string | null }
}
interface RunInputDataset { dataset_version_id: string; role: string; schema_hash: string; slice_ref: string; dataset_id?: string; dataset_name?: string; version?: string; source?: string }
interface RunAttempt { id: string; attempt_no: number; runner_kind: string; state: string; runner_exec_handle: string; started_at?: string | null; finished_at?: string | null; exit_code: number | null }
interface RunDetail extends RunDisplayIdentity {
  id: string
  project_id: string
  experiment_id: string
  name: string
  status: string
  source: string
  framework: string
  started_at?: string | null
  ended_at?: string | null
  job?: { id: string; state: string; name?: string } | null
  attempt?: RunAttempt | null
  params: RunParam[]
  tags: RunTag[]
  metrics_summary: RunMetricSummary[]
  artifact_refs: RunArtifactRef[]
  input_datasets: RunInputDataset[]
}

const props = withDefaults(defineProps<{ runId: string; embedded?: boolean }>(), { embedded: false })
const emit = defineEmits<{ close: [] }>()
const router = useRouter()
const route = useRoute()
const { apiCall, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const loadError = ref('')
const run = ref<RunDetail>(emptyRun())
let latestLoadRequest = 0

const hasRun = computed(() => run.value.id.length > 0)
const detailTitle = computed(() => (
  hasRun.value
    ? formatRunDisplayName(run.value, t('training_core.runDetail.unnamed', '未命名记录'))
    : t('training_core.runDetail.title', '记录详情')
))
const linkedJobName = computed(() => run.value.job_name || run.value.job?.name || t('training_core.runDetail.openLinkedJob', '打开关联训练任务'))
const canReadJob = computed(() => hasPermission('plugin.training-core.job.read'))
const canReadDataset = computed(() => hasPermission('plugin.training-core.dataset.read'))
const canReadTensorBoard = computed(() => hasPermission('plugin.training-core.tensorboard.read'))
const canManageTensorBoard = computed(() => hasPermission('plugin.training-core.tensorboard.admin'))

function emptyRun(): RunDetail {
  return {
    id: '', project_id: '', experiment_id: '', name: '', status: '', source: '', framework: '',
    started_at: null, ended_at: null, job: null, attempt: null,
    params: [], tags: [], metrics_summary: [], artifact_refs: [], input_datasets: [],
  }
}

async function load(options: { clearCurrent?: boolean } = {}): Promise<void> {
  const request = ++latestLoadRequest
  const targetRunId = props.runId
  loading.value = true
  loadError.value = ''
  if (options.clearCurrent) run.value = emptyRun()
  try {
    const response = await apiCall<unknown>(c => c.get<RunDetail>(trainingEndpoints.tracking.runDetail(targetRunId)), { silent: true })
    if (!isRunDetail(response)) throw new Error('Training run detail response unavailable')
    if (request !== latestLoadRequest || props.runId !== targetRunId) return
    run.value = response
  } catch {
    if (request !== latestLoadRequest || props.runId !== targetRunId) return
    run.value = emptyRun()
    loadError.value = t('training_core.runDetail.errors.loadFailed', '无法加载 Run 详情，请重试')
  } finally {
    if (request === latestLoadRequest) loading.value = false
  }
}

const { goBack: navigateBack } = useTrainingPageBack({
  fallback: () => {
    if (hasRun.value && run.value.experiment_id) {
      const query = { ...route.query }
      delete query.runId
      return { path: `/plugins/training-core/experiments/${run.value.experiment_id}/runs`, query, hash: route.hash }
    }
    return '/plugins/training-core/projects'
  },
})

function goBack() {
  if (props.embedded) {
    emit('close')
    return
  }
  void navigateBack()
}

function statusColor(status: string): string {
  if (status === 'finished' || status === 'completed') return 'success'
  if (status === 'running') return 'info'
  if (status === 'failed' || status === 'killed') return 'error'
  if (status === 'cancelled' || status === 'preempted') return 'warning'
  return 'default'
}

function statusLabel(status: string): string {
  if (status === 'completed') return t('training_core.jobStates.completed', '已完成')
  if (status === 'pending') return t('training_core.jobStates.pending', '等待中')
  if (status === 'preempted') return t('training_core.jobStates.preempted', '已抢占')
  const labels: Record<string, string> = {
    running: '运行中',
    finished: '已完成',
    failed: '失败',
    cancelled: '已取消',
    killed: '已终止',
  }
  return labels[status]
    ? t(`training_core.runList.statuses.${status}`, labels[status])
    : t('training_core.runList.statuses.unknown', '未知状态')
}

function sourceLabel(source: string): string {
  const labels: Record<string, string> = {
    sdk: 'SDK',
    runner: 'Runner',
    manual: '手动记录',
    framework: '框架',
    framework_epoch: '框架 Epoch',
    framework_eval: '框架评估',
    framework_final: '框架最终结果',
    tensorboard: 'TensorBoard',
    log_parser: '日志解析器',
  }
  return labels[source]
    ? t(`training_core.runDetail.sources.${source}`, labels[source])
    : t('training_core.runDetail.sources.unknown', '受控来源')
}

function artifactKindLabel(kind: string): string {
  const labels: Record<string, string> = {
    checkpoint: 'Checkpoint',
    model: '模型',
    metric: '指标',
    log: '日志',
    tensorboard: 'TensorBoard',
    archive: '归档',
    other: '其他',
  }
  return labels[kind]
    ? t(`training_core.runDetail.artifactKinds.${kind}`, labels[kind])
    : t('training_core.runDetail.artifactKinds.unknown', '产物')
}

function runnerKindLabel(kind: string | null | undefined): string {
  const labels: Record<string, string> = {
    docker: 'Docker',
    venv: 'Python venv',
  }
  const key = String(kind || '').trim()
  return labels[key]
    ? t(`training_core.runDetail.runnerKinds.${key}`, labels[key])
    : t('training_core.runDetail.runnerKinds.unknown', '运行环境')
}

function datasetRoleLabel(role: string | null | undefined): string {
  const labels: Record<string, string> = {
    input: '任务输入',
    train: '训练',
    validation: '验证',
    val: '验证',
    test: '测试',
    inference: '推理',
  }
  const key = String(role || '').trim()
  return labels[key]
    ? t(`training_core.runDetail.datasetRoles.${key}`, labels[key])
    : t('training_core.runDetail.datasetRoles.unknown', '数据用途')
}

function formatTime(value?: string | null): string {
  if (!value) return ''
  try { return new Date(value).toLocaleString() } catch { return value }
}

function formatBytes(bytes?: number | null): string {
  if (!bytes) return '-'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function artifactIcon(kind: string): string {
  if (kind === 'model') return 'mdi-brain'
  if (kind === 'checkpoint') return 'mdi-content-save'
  if (kind === 'log') return 'mdi-file-document'
  return 'mdi-file'
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isRunDetail(value: unknown): value is RunDetail {
  if (!isRecord(value)) return false
  return (
    typeof value.id === 'string' &&
    typeof value.project_id === 'string' &&
    typeof value.experiment_id === 'string' &&
    typeof value.name === 'string' &&
    typeof value.status === 'string' &&
    typeof value.source === 'string' &&
    typeof value.framework === 'string' &&
    Array.isArray(value.params) &&
    Array.isArray(value.tags) &&
    Array.isArray(value.metrics_summary) &&
    Array.isArray(value.artifact_refs) &&
    Array.isArray(value.input_datasets)
  )
}

watch(() => props.runId, () => { void load({ clearCurrent: true }) })
onMounted(() => { void load() })
</script>

<style scoped>
.training-run-detail {
  container-type: inline-size;
  min-width: 0;
  max-width: 100%;
  color: rgb(var(--v-theme-on-background));
}

.training-run-detail__heading {
  flex: 1;
  min-width: 0;
}

.training-run-detail__header {
  margin-bottom: 16px;
  gap: 8px;
}

.training-run-detail__header :deep(.sm-page-header__row) {
  align-items: center;
}

.training-run-detail__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
  min-width: 0;
}

.training-run-detail__icon-btn {
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}

.training-run-detail__icon-btn:hover {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.training-run-detail__refresh-btn {
  height: 32px !important;
  min-height: 32px !important;
  padding-inline: 14px !important;
  border-radius: var(--sm-radius, 8px) !important;
  font-size: 12.5px;
  font-weight: 600;
}

.training-run-detail__loading {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  min-height: 220px;
  padding: 24px 16px;
}

.training-run-detail__loading-bar {
  max-width: 240px;
}

.training-run-detail__layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.training-run-detail__main,
.training-run-detail__side {
  display: grid;
  gap: 16px;
  min-width: 0;
}

@container (min-width: 1040px) {
  .training-run-detail__layout {
    grid-template-columns: minmax(0, 1.55fr) minmax(300px, 380px);
  }
}

.training-run-detail__card {
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  background-color: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  overflow: hidden;
}

.training-run-detail__card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 46px;
  padding: 10px 18px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  font-size: 0.9375rem;
  font-weight: 600;
  line-height: 1.4;
}

.training-run-detail__card-icon {
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.training-run-detail__card-body {
  padding: 16px 18px !important;
}

.training-run-detail__params-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 16px 24px;
}

.training-run-detail__group {
  min-width: 0;
}

.training-run-detail__group-title {
  margin: 0 0 8px;
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.training-run-detail__param-list {
  display: grid;
  gap: 4px;
}

.training-run-detail__param-row {
  display: grid;
  grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.1fr);
  gap: 12px;
  align-items: baseline;
  padding: 6px 10px;
  border-radius: 6px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 16%, transparent);
}

.training-run-detail__param-key {
  min-width: 0;
  overflow-wrap: anywhere;
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-size: 0.8125rem;
}

.training-run-detail__param-value {
  min-width: 0;
  overflow-wrap: anywhere;
  font-size: 0.8125rem;
}

.training-run-detail__tag-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.training-run-detail__tag-list :deep(.v-chip) {
  max-width: 100%;
}

.training-run-detail__tag-list :deep(.v-chip__content) {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-run-detail__empty {
  display: flex;
  align-items: center;
  min-height: 40px;
  margin: 0;
  font-size: 0.8125rem;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.training-run-detail__meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px 16px;
  margin: 0;
}

@container (min-width: 760px) and (max-width: 1039px) {
  .training-run-detail__meta-grid {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}

@container (max-width: 360px) {
  .training-run-detail__meta-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.training-run-detail__meta-item {
  min-width: 0;
}

.training-run-detail__meta-item dt {
  margin: 0 0 3px;
  font-size: 0.75rem;
  line-height: 1.4;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.training-run-detail__meta-item dd {
  margin: 0;
  font-size: 0.8125rem;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.training-run-detail__time {
  font-variant-numeric: tabular-nums;
}

.training-run-detail__job-link {
  height: 1.45em !important;
  min-height: 1.45em !important;
  padding-inline: 0 !important;
  justify-content: flex-start;
  max-width: 100%;
  min-width: 0;
  font-size: 0.8125rem;
  text-transform: none;
  letter-spacing: normal;
}

.training-run-detail__job-link :deep(.v-btn__content), .training-run-detail__job-link span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.training-run-detail__resource-section + .training-run-detail__resource-section {
  border-top: 1px solid rgba(var(--v-border-color), 0.14);
}

.training-run-detail__resource-list {
  display: grid;
  gap: 10px;
}

.training-run-detail__resource-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.training-run-detail__resource-icon {
  flex-shrink: 0;
  margin-top: 2px;
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.training-run-detail__resource-copy {
  flex: 1;
  min-width: 0;
}

.training-run-detail__resource-name {
  min-width: 0;
  font-size: 0.8125rem;
  font-weight: 600;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.training-run-detail__resource-meta {
  min-width: 0;
  margin-top: 1px;
  font-size: 0.75rem;
  line-height: 1.4;
  color: rgba(var(--v-theme-on-surface), 0.62);
  overflow-wrap: anywhere;
}

.training-run-detail__panels {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  min-width: 0;
  margin-top: 16px;
}

@container (min-width: 1040px) {
  .training-run-detail__panels--split {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.font-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

@container (max-width: 600px) {
  .training-run-detail__card-head {
    padding: 10px 14px;
  }

  .training-run-detail__card-body {
    padding: 12px 14px !important;
  }

  .training-run-detail__param-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 2px;
  }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background-color: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}
</style>
