<template>
  <v-container fluid class="training-run-detail" :class="props.embedded ? 'sm-detail-panel sm-detail-panel--scrollable pa-0' : 'pa-4'">
    <div class="d-flex align-center ga-3" :class="props.embedded ? 'sm-detail-panel__header' : 'mb-4'">
      <v-btn
        v-if="!props.embedded"
        icon="mdi-arrow-left"
        variant="text"
        :aria-label="t('training_core.runDetail.actions.back', '返回')"
        :title="t('training_core.runDetail.actions.back', '返回')"
        @click="goBack"
      />
      <div class="training-run-detail__heading">
        <PluginExpandableTitle :title="hasRun ? (run.name || t('training_core.runDetail.unnamed', '未命名 Run')) : t('training_core.runDetail.title', 'Run 详情')"
          :reset-key="props.runId" collapsible :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" />
        <v-chip v-if="hasRun" size="small" :color="statusColor(run.status)" variant="tonal" class="mt-1">{{ statusLabel(run.status) }}</v-chip>
      </div>
      <div v-if="props.embedded" class="sm-detail-panel__tools">
        <v-btn icon="mdi-refresh" variant="text" :loading="loading" :aria-label="t('training_core.runDetail.actions.refresh', '刷新')"
          :title="t('training_core.runDetail.actions.refresh', '刷新')" @click="() => void load()" />
        <v-btn icon="mdi-close" variant="text" :aria-label="t('training_core.common.actions.close', '关闭')"
          :title="t('training_core.common.actions.close', '关闭')" @click="goBack" />
      </div>
      <v-btn
        v-else
        variant="tonal"
        prepend-icon="mdi-refresh"
        :loading="loading"
        :aria-label="t('training_core.runDetail.actions.refresh', '刷新')"
        @click="() => void load()"
      >
        {{ t('training_core.common.actions.refresh', '刷新') }}
      </v-btn>
    </div>

    <div :class="{ 'sm-detail-panel__body': props.embedded }">
    <v-alert v-if="loadError" type="error" variant="tonal" class="mb-4">
      <span>{{ loadError }}</span>
      <template #append>
        <v-btn variant="text" size="small" :loading="loading" @click="() => void load()">
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </template>
    </v-alert>
    <div v-else-if="loading && !hasRun" class="text-body-2 text-medium-emphasis py-8 text-center">
      {{ t('training_core.common.loading', '加载中...') }}
    </div>

    <v-row v-else-if="hasRun">
      <v-col cols="12" :md="props.embedded ? 12 : 8">
        <v-card variant="outlined" class="mb-4">
          <v-card-title class="text-subtitle-1">
            {{ t('training_core.runDetail.tabs.metrics', '指标') }}
          </v-card-title>
          <v-card-text>
            <div v-if="metricsSummary.length === 0" class="text-center text-medium-emphasis py-4">
              {{ t('training_core.runMetrics.empty', '暂无指标数据') }}
            </div>
            <v-list v-else density="compact" class="mb-2">
              <v-list-item v-for="m in metricsSummary" :key="`${m.name}-${m.rank}`" density="compact">
                <v-list-item-title>
                  <strong>{{ m.name }}</strong>
                  <span v-if="m.rank" class="text-medium-emphasis">{{ t('training_core.runDetail.rank', 'Rank {rank}', { rank: m.rank }) }}</span>
                </v-list-item-title>
                <v-list-item-subtitle>
                  {{ t('training_core.runDetail.metricSummary', '最新 {value} @ step {step} · 共 {count} 样本', { value: m.last_value, step: m.last_step, count: m.sample_count }) }}
                </v-list-item-subtitle>
              </v-list-item>
            </v-list>
            <RunMetricPanel :run-id="runId" />
          </v-card-text>
        </v-card>

        <v-card variant="outlined" class="mb-4">
          <v-card-title class="text-subtitle-1">
            {{ t('training_core.runDetail.tabs.params', '参数与标签') }}
          </v-card-title>
          <v-card-text>
            <v-row>
              <v-col cols="12" md="6">
                <div class="text-caption text-medium-emphasis mb-1">{{ t('training_core.runDetail.params', '参数') }}</div>
                <v-list density="compact">
                  <v-list-item v-for="p in run.params" :key="p.key" density="compact">
                    <v-list-item-title class="font-mono"><strong>{{ p.key }}</strong></v-list-item-title>
                    <v-list-item-subtitle class="font-mono">{{ p.value }}</v-list-item-subtitle>
                  </v-list-item>
                  <v-list-item v-if="run.params.length === 0" density="compact">
                    <span class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span>
                  </v-list-item>
                </v-list>
              </v-col>
              <v-col cols="12" md="6">
                <div class="text-caption text-medium-emphasis mb-1">{{ t('training_core.runDetail.tags', '标签') }}</div>
                <div class="d-flex flex-wrap ga-2">
                  <v-chip v-for="tag in run.tags" :key="tag.key" size="small" variant="tonal">
                    {{ tag.key }}={{ tag.value }}
                  </v-chip>
                  <span v-if="run.tags.length === 0" class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span>
                </div>
              </v-col>
            </v-row>
          </v-card-text>
        </v-card>
      </v-col>

      <v-col cols="12" :md="props.embedded ? 12 : 4">
        <v-card variant="outlined" class="mb-4">
          <v-card-title class="text-subtitle-1">{{ t('training_core.runDetail.meta', '元数据') }}</v-card-title>
          <v-card-text class="text-body-2 training-run-detail__facts">
            <div>
              <div class="text-caption text-medium-emphasis">{{ t('training_core.runDetail.source', '来源') }}</div>
              <div>{{ sourceLabel(run.source) }}</div>
            </div>
            <div>
              <div class="text-caption text-medium-emphasis">{{ t('training_core.runDetail.framework', '框架') }}</div>
              <div>{{ run.framework || '-' }}</div>
            </div>
            <div v-if="run.job" class="training-run-detail__fact--wide">
              <div class="text-caption text-medium-emphasis">{{ t('training_core.runDetail.job', '关联任务') }}</div>
              <v-btn variant="text" color="primary" size="small" :disabled="!canReadJob" :to="canReadJob ? `/plugins/training-core/jobs/${run.job.id}` : undefined">
                {{ t('training_core.runDetail.openLinkedJob', '打开关联训练任务') }}
              </v-btn>
            </div>
            <div v-if="run.attempt" class="training-run-detail__fact--wide">
              <div class="text-caption text-medium-emphasis">{{ t('training_core.runDetail.attempt', '执行尝试') }}</div>
              <div>{{ t('training_core.runDetail.attemptSummary', '第 {attempt} 次 · {runner} · {state}', { attempt: run.attempt.attempt_no, runner: runnerKindLabel(run.attempt.runner_kind), state: statusLabel(run.attempt.state) }) }}</div>
              <div v-if="run.attempt.exit_code !== null" class="text-caption">
                {{ t('training_core.runDetail.exitCode', '退出码：{code}', { code: run.attempt.exit_code }) }}
              </div>
            </div>
            <div>
              <div class="text-caption text-medium-emphasis">{{ t('training_core.runDetail.startedAt', '开始时间') }}</div>
              <div>{{ formatTime(run.started_at) || '-' }}</div>
            </div>
            <div>
              <div class="text-caption text-medium-emphasis">{{ t('training_core.runDetail.endedAt', '结束时间') }}</div>
              <div>{{ formatTime(run.ended_at) || '-' }}</div>
            </div>
          </v-card-text>
        </v-card>

        <v-card variant="outlined">
          <section class="training-run-detail__resource-section">
            <v-card-title class="text-subtitle-1">{{ t('training_core.runDetail.tabs.artifacts', '产物') }}</v-card-title>
            <v-card-text>
              <v-list v-if="run.artifact_refs.length" density="compact">
                <v-list-item v-for="a in run.artifact_refs" :key="a.artifact_id" density="compact">
                  <v-list-item-title>
                    <v-icon size="small" class="mr-1" :icon="artifactIcon(a.kind)" />
                    <strong>{{ a.artifact?.name || a.logical_path || t('training_core.runDetail.artifact', '未命名产物') }}</strong>
                  </v-list-item-title>
                  <v-list-item-subtitle>
                    {{ artifactKindLabel(a.kind) }} · {{ formatBytes(a.artifact?.size_bytes) }}
                  </v-list-item-subtitle>
                </v-list-item>
              </v-list>
              <span v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.runDetail.noArtifacts') }}</span>
            </v-card-text>
          </section>
          <section class="training-run-detail__resource-section">
            <v-card-title class="text-subtitle-1">{{ t('training_core.runDetail.tabs.datasets', '输入数据集') }}</v-card-title>
            <v-card-text>
              <v-list v-if="run.input_datasets.length" density="compact">
                <v-list-item v-for="d in run.input_datasets" :key="`${d.dataset_version_id}-${d.role}`" density="compact">
                  <v-list-item-title>
                    <v-chip size="x-small" variant="tonal" class="mr-1">{{ datasetRoleLabel(d.role) }}</v-chip>
                    {{ t('training_core.runDetail.datasetVersion', '数据集版本') }}
                  </v-list-item-title>
                  <v-list-item-subtitle>
                    {{ d.slice_ref || t('training_core.runDetail.datasetVersionUnavailable', '未提供切片信息') }}
                  </v-list-item-subtitle>
                </v-list-item>
              </v-list>
              <span v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.runDetail.noInputDatasets') }}</span>
            </v-card-text>
          </section>
        </v-card>
      </v-col>
    </v-row>

    <v-row v-if="hasRun && !loadError" class="mt-2">
      <v-col cols="12" :md="props.embedded || !canReadTensorBoard ? 12 : 6">
        <UnifiedTimelinePanel
          :project-id="run.project_id"
          :run-id="runId"
        />
      </v-col>
      <v-col v-if="canReadTensorBoard" cols="12" :md="props.embedded ? 12 : 6">
        <TensorBoardSessionsPanel
          :project-id="run.project_id"
          :run-id="runId"
          :job-id="run.job?.id"
          :can-manage="canManageTensorBoard"
        />
      </v-col>
    </v-row>
    </div>
  </v-container>
</template>

<script setup lang="ts">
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
  artifact?: { name: string; object_key: string; size_bytes: number; sha256: string; content_type: string; artifact_type: string; created_at?: string | null }
}
interface RunInputDataset { dataset_version_id: string; role: string; schema_hash: string; slice_ref: string }
interface RunAttempt { id: string; attempt_no: number; runner_kind: string; state: string; runner_exec_handle: string; started_at?: string | null; finished_at?: string | null; exit_code: number | null }
interface RunDetail {
  id: string
  project_id: string
  experiment_id: string
  name: string
  status: string
  source: string
  framework: string
  started_at?: string | null
  ended_at?: string | null
  job?: { id: string; state: string } | null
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

const metricsSummary = computed(() => run.value.metrics_summary || [])
const hasRun = computed(() => run.value.id.length > 0)
const canReadJob = computed(() => hasPermission('plugin.training-core.job.read'))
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
.training-run-detail__heading {
  flex: 1;
  min-width: 0;
}

.training-run-detail__facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.training-run-detail__facts > div {
  min-width: 0;
  overflow-wrap: anywhere;
}

.training-run-detail__fact--wide {
  grid-column: 1 / -1;
}

.training-run-detail__resource-section + .training-run-detail__resource-section {
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.font-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background-color: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}
</style>
