<template>
  <v-container fluid class="training-pipeline-run-detail pa-0">
    <div v-if="loading && !run" class="training-pipeline-run-detail__loading pa-4" role="status">
      <v-skeleton-loader type="heading, divider, list-item-two-line@4" class="w-100" />
    </div>
    <v-alert v-else-if="pageError" type="error" variant="tonal" class="mb-4">
      <div class="d-flex align-center justify-space-between flex-wrap ga-3">
        <span>{{ pageError }}</span>
        <v-btn v-if="pageErrorRetryable" variant="text" color="error" :loading="loading" @click="loadRun">{{ t('training_core.common.actions.retry', '重试') }}</v-btn>
        <!-- 不可重试的失败（如 404/403）提供返回入口，避免深链进入后无路可走 -->
        <v-btn v-else variant="text" color="error" @click="goBack">{{ t('training_core.common.actions.back', '返回') }}</v-btn>
      </div>
    </v-alert>

    <template v-else-if="run">
      <v-alert v-if="pollingError" type="warning" variant="tonal" density="compact" class="mb-4" role="status">
        <div class="d-flex align-center justify-space-between flex-wrap ga-3">
          <span>{{ pollingError }}</span>
          <v-btn variant="text" color="warning" :loading="loading" @click="loadRun">{{ t('training_core.pipelines.runPage.refresh', '刷新') }}</v-btn>
        </div>
      </v-alert>
      <v-alert v-if="lineageError" type="warning" variant="tonal" density="compact" class="mb-4" role="status">
        <div class="d-flex align-center justify-space-between flex-wrap ga-3">
          <span>{{ lineageError }}</span>
          <v-btn variant="text" color="warning" :loading="lineageLoading" @click="retryLineage">
            {{ t('training_core.pipelines.runPage.retryLineage', '重试') }}
          </v-btn>
        </div>
      </v-alert>
      <header class="training-pipeline-run-detail__header">
        <div class="training-pipeline-run-detail__breadcrumb">
          <v-btn icon="mdi-arrow-left" size="small" variant="text" :aria-label="t('training_core.pipelines.runPage.back', '返回')" @click="goBack" />
          <button type="button" class="training-pipeline-run-detail__breadcrumb-link" @click="goToPipelines">{{ t('training_core.pipelines.title', '流水线') }}</button>
          <v-icon size="14" class="mx-1">mdi-chevron-right</v-icon>
          <span class="text-medium-emphasis text-truncate">{{ run.pipeline_name }}</span>
        </div>
        <div class="training-pipeline-run-detail__hero">
          <div class="min-width-0">
            <h1 class="training-pipeline-run-detail__title">{{ run.pipeline_name }}</h1>
            <div class="training-pipeline-run-detail__meta">
              <v-chip :color="stateColor(run.state)" size="small" variant="tonal">{{ stateLabel(run.state) }}</v-chip>
              <span v-if="run.pipeline_version !== null" class="text-body-2 text-medium-emphasis">{{ t('training_core.pipelines.runPage.versionValue', '流水线版本 v{value}', { value: run.pipeline_version }) }}</span>
              <span v-if="run.trigger_mode" class="text-body-2 text-medium-emphasis">{{ triggerModeLabel(run.trigger_mode) }}</span>
              <span v-if="run.triggered_by" class="text-body-2 text-medium-emphasis">{{ run.triggered_by }}</span>
            </div>
          </div>
          <div class="training-pipeline-run-detail__actions">
            <v-btn v-if="canRun && isRunning" color="error" variant="tonal" prepend-icon="mdi-stop-circle-outline" :loading="cancelling" @click="cancelRun">{{ t('training_core.pipelines.cancelRun', '取消运行') }}</v-btn>
            <v-btn v-if="canRun && !isRunning" class="training-pipeline-run-detail__desktop-action" color="primary" prepend-icon="mdi-replay" :loading="rerunning" @click="rerunRun">{{ t('training_core.pipelines.runPage.rerun', '重新运行') }}</v-btn>
            <v-btn class="training-pipeline-run-detail__desktop-action" icon="mdi-refresh" variant="text" :aria-label="t('training_core.pipelines.runPage.refresh', '刷新')" :title="t('training_core.pipelines.runPage.refresh', '刷新')" :loading="loading" @click="loadRun" />
            <v-menu location="bottom end">
              <template #activator="{ props: menuProps }">
                <v-btn v-bind="menuProps" class="training-pipeline-run-detail__mobile-menu" icon="mdi-dots-vertical" variant="outlined" :aria-label="t('training_core.pipelines.runPage.moreActions', '更多操作')" :title="t('training_core.pipelines.runPage.moreActions', '更多操作')" />
              </template>
              <v-list density="compact">
                <v-list-item v-if="canRun && !isRunning" prepend-icon="mdi-replay" :title="t('training_core.pipelines.runPage.rerun', '重新运行')" :disabled="rerunning" @click="rerunRun" />
                <v-list-item prepend-icon="mdi-refresh" :title="t('training_core.pipelines.runPage.refresh', '刷新')" :disabled="loading" @click="loadRun" />
              </v-list>
            </v-menu>
          </div>
        </div>
      </header>

      <section class="training-pipeline-run-detail__lifecycle" :aria-label="t('training_core.pipelines.runPage.lifecycleAria', '流水线执行生命周期')">
        <ol class="training-pipeline-run-detail__lifecycle-list">
          <li v-for="(item, index) in lifecycleItems" :key="item.key" class="training-pipeline-run-detail__lifecycle-item" :class="lifecycleClass(item)">
            <div class="training-pipeline-run-detail__lifecycle-card">
              <span class="training-pipeline-run-detail__lifecycle-node"><v-icon size="18">{{ lifecycleIcon(item) }}</v-icon></span>
              <span class="training-pipeline-run-detail__lifecycle-copy">
                <strong
                  class="training-pipeline-run-detail__lifecycle-label"
                  :title="item.label"
                >{{ item.label }}</strong>
                <small class="training-pipeline-run-detail__lifecycle-meta">
                  <span class="training-pipeline-run-detail__lifecycle-state">{{ stateLabel(item.state) }}</span>
                  <time
                    v-if="item.time"
                    class="training-pipeline-run-detail__lifecycle-time"
                    :datetime="item.time"
                    :title="formatLifecycleTime(item.time)"
                  >{{ formatLifecycleTime(item.time) }}</time>
                </small>
              </span>
            </div>
            <v-icon v-if="index < lifecycleItems.length - 1" class="training-pipeline-run-detail__lifecycle-connector" size="18" aria-hidden="true">mdi-arrow-right</v-icon>
          </li>
        </ol>
      </section>

      <v-tabs v-model="activeTab" color="primary" class="training-pipeline-run-detail__tabs" show-arrows>
        <v-tab value="overview">{{ t('training_core.pipelines.runPage.tabs.overview', '概览') }}</v-tab>
        <v-tab value="steps">{{ t('training_core.pipelines.runPage.tabs.steps', '节点') }}</v-tab>
        <v-tab value="logs">{{ t('training_core.pipelines.runPage.tabs.logs', '日志') }}</v-tab>
        <v-tab value="events">{{ t('training_core.pipelines.runPage.tabs.events', '事件') }}</v-tab>
        <v-tab value="artifacts">{{ t('training_core.pipelines.runPage.tabs.artifacts', '产物') }}</v-tab>
      </v-tabs>

      <v-window v-model="activeTab" :touch="false" class="training-pipeline-run-detail__window">
        <v-window-item value="overview" :transition="false" :reverse-transition="false">
          <div class="training-pipeline-run-detail__overview-grid">
            <div class="training-pipeline-run-detail__main-column">
              <v-card variant="outlined" class="training-pipeline-run-detail__surface-card training-pipeline-run-detail__execution-card">
                <v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-chart-timeline-variant</v-icon>{{ t('training_core.pipelines.runPage.executionOverview', '执行概览') }}</v-card-title>
                <v-divider />
                <v-card-text class="training-pipeline-run-detail__execution-content">
                  <div class="training-pipeline-run-detail__execution-layout">
                    <section class="training-pipeline-run-detail__execution-section training-pipeline-run-detail__lifecycle-section">
                      <h3 class="training-pipeline-run-detail__subsection-title">{{ t('training_core.pipelines.runPage.stepLifecycle', '训练节点生命周期') }}</h3>
                      <ol v-if="lifecycleItems.length" class="training-pipeline-run-detail__step-lifecycle-list">
                        <li v-for="item in lifecycleItems" :key="'overview-' + item.key" class="training-pipeline-run-detail__step-lifecycle-item" :class="lifecycleClass(item)">
                          <span class="training-pipeline-run-detail__step-lifecycle-node"><v-icon size="16">{{ lifecycleIcon(item) }}</v-icon></span>
                          <span class="training-pipeline-run-detail__lifecycle-copy"><strong :title="item.label">{{ item.label }}</strong><small class="training-pipeline-run-detail__lifecycle-meta"><span class="training-pipeline-run-detail__lifecycle-state">{{ stateLabel(item.state) }}</span><time v-if="item.time" class="training-pipeline-run-detail__lifecycle-time" :datetime="item.time" :title="formatLifecycleTime(item.time)">{{ formatLifecycleTime(item.time) }}</time></small></span>
                        </li>
                      </ol>
                      <div v-else class="training-pipeline-run-detail__empty"><v-icon size="28">mdi-vector-polyline-remove</v-icon><span>{{ t('training_core.pipelines.noStepRuns', '暂无步骤运行记录') }}</span></div>
                    </section>
                    <section class="training-pipeline-run-detail__execution-section training-pipeline-run-detail__input-section">
                      <h3 class="training-pipeline-run-detail__subsection-title"><v-icon size="18" class="me-2">mdi-database-arrow-right-outline</v-icon>{{ t('training_core.pipelines.runPage.inputs', '输入信息') }}</h3>
                      <dl v-if="inputGroups.some(group => group.items.length)" class="training-pipeline-run-detail__input-list">
                        <div v-for="group in inputGroups" :key="group.key" class="training-pipeline-run-detail__input-row">
                          <dt>{{ group.label }}</dt>
                          <dd><div v-if="group.items.length" class="training-pipeline-run-detail__reference-list"><div v-for="item in group.items" :key="group.key + '-' + item.label + '-' + item.step_name" class="training-pipeline-run-detail__reference-item"><v-icon color="primary" size="18">{{ referenceIcon(group.key) }}</v-icon><span class="training-pipeline-run-detail__reference-copy"><span class="training-pipeline-run-detail__reference-value" :title="item.label">{{ item.label }}</span></span></div></div><span v-else class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span></dd>
                        </div>
                      </dl>
                      <div v-else class="training-pipeline-run-detail__empty"><v-icon size="28">mdi-database-off-outline</v-icon><span>{{ t('training_core.pipelines.runPage.noResource', '暂无资源请求') }}</span></div>
                    </section>
                    <section class="training-pipeline-run-detail__execution-section training-pipeline-run-detail__resource-section">
                      <h3 class="training-pipeline-run-detail__subsection-title"><v-icon size="18" class="me-2">mdi-memory</v-icon>{{ t('training_core.pipelines.runPage.resources', '资源请求') }}</h3>
                      <div v-if="run.inputs?.gpu_requests.length" class="training-pipeline-run-detail__resource-list"><div v-for="request in run.inputs.gpu_requests" :key="request.step_name + '-' + request.vendor + '-' + request.count" class="training-pipeline-run-detail__resource-row"><v-icon color="primary" size="20">mdi-expansion-card-variant</v-icon><div class="min-width-0"><div class="text-body-2">{{ formatGpuRequest(request) }}</div><div class="text-caption text-medium-emphasis">{{ request.step_name }}</div></div></div></div>
                      <div v-else class="training-pipeline-run-detail__empty"><v-icon size="28">mdi-memory</v-icon><span>{{ t('training_core.pipelines.runPage.noResource', '暂无资源请求') }}</span></div>
                    </section>
                  </div>
                  <v-alert v-if="run.error_message" type="error" variant="tonal" density="compact" class="mt-4">{{ run.error_message }}</v-alert>
                </v-card-text>
              </v-card>

              <div class="training-pipeline-run-detail__overview-bottom-grid">
                <v-card variant="outlined" class="training-pipeline-run-detail__surface-card training-pipeline-run-detail__summary-card">
                  <v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-clipboard-text-clock-outline</v-icon>{{ t('training_core.pipelines.runPage.runSummary', '运行摘要') }}</v-card-title>
                  <v-divider />
                  <v-card-text>
                    <dl class="training-pipeline-run-detail__summary-list">
                      <div><dt>{{ t('training_core.pipelines.pipelineName', '流水线') }}</dt><dd>{{ run.pipeline_name }}</dd></div>
                      <div><dt>{{ t('training_core.pipelines.pipelineVersion', '流水线版本') }}</dt><dd>{{ run.pipeline_version === null ? t('training_core.common.empty', '-') : 'v' + run.pipeline_version }}</dd></div>
                      <div><dt>{{ t('training_core.pipelines.runPage.triggerMode', '触发方式') }}</dt><dd>{{ triggerModeLabel(run.trigger_mode) }}</dd></div>
                      <div><dt>{{ t('training_core.pipelines.startedAt', '开始时间') }}</dt><dd>{{ formatTime(run.started_at) }}</dd></div>
                      <div><dt>{{ t('training_core.pipelines.runPage.duration', '耗时') }}</dt><dd>{{ formatDuration(run.duration_seconds) }}</dd></div>
                      <div><dt>{{ t('training_core.pipelines.state', '状态') }}</dt><dd><v-chip :color="stateColor(run.state)" size="small" variant="tonal">{{ stateLabel(run.state) }}</v-chip></dd></div>
                    </dl>
                  </v-card-text>
                </v-card>

                <v-card variant="outlined" class="training-pipeline-run-detail__surface-card training-pipeline-run-detail__timeline-card">
                  <v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-timeline-clock-outline</v-icon>{{ t('training_core.pipelines.runPage.eventTimeline', '事件时间线') }}</v-card-title>
                  <v-divider />
                  <v-card-text><PipelineRunEventTimeline :events="events" /></v-card-text>
                </v-card>

              </div>
            </div>

            <aside class="training-pipeline-run-detail__side-column">
              <div class="training-pipeline-run-detail__logs-card">
                <LogTail v-if="activeTab === 'overview' && activeJobId" :job-id="activeJobId" :finished="activeJobFinished" compact />
                <div v-else class="training-pipeline-run-detail__empty training-pipeline-run-detail__empty--log" role="status"><span>{{ t('training_core.pipelines.runPage.noJobForLogs', '步骤尚未创建训练任务') }}</span></div>
              </div>

              <v-card variant="outlined" class="training-pipeline-run-detail__surface-card training-pipeline-run-detail__steps-card">
                <v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-vector-polyline</v-icon>{{ t('training_core.pipelines.runPage.stepExecution', '节点执行详情') }}<span class="text-caption text-medium-emphasis ms-2">{{ stepRuns.length }}</span></v-card-title>
                <v-divider />
                <v-card-text class="pa-0">
                  <div v-if="stepRuns.length" class="training-pipeline-run-detail__overview-step-list"><div v-for="step in stepRuns" :key="'summary-' + step.step_run_id" class="training-pipeline-run-detail__overview-step-row"><div class="min-width-0"><strong class="d-block text-truncate">{{ step.step_name || step.step_key }}</strong><small class="text-medium-emphasis">{{ step.step_key }}</small></div><v-chip :color="stateColor(step.state)" size="x-small" variant="tonal">{{ stateLabel(step.state) }}</v-chip><span class="text-caption text-medium-emphasis">{{ formatDuration(step.duration_seconds) }}</span></div></div>
                  <div v-else class="training-pipeline-run-detail__empty"><v-icon size="28">mdi-vector-polyline-remove</v-icon><span>{{ t('training_core.pipelines.noStepRuns', '暂无步骤运行记录') }}</span></div>
                </v-card-text>
              </v-card>

            </aside>
          </div>
        </v-window-item>

        <v-window-item value="steps" :transition="false" :reverse-transition="false">
          <v-card variant="outlined" class="training-pipeline-run-detail__surface-card">
            <v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-vector-polyline</v-icon>{{ t('training_core.pipelines.runPage.stepExecution', '节点执行详情') }}<span class="text-caption text-medium-emphasis ms-2">{{ stepRuns.length }}</span></v-card-title>
            <v-divider />
            <v-card-text class="pa-0">
              <div v-if="stepRuns.length" class="training-pipeline-run-detail__table-wrap"><v-table class="training-pipeline-run-detail__step-table" density="comfortable"><thead><tr><th>{{ t('training_core.pipelines.stepKey', '步骤 Key') }}</th><th>{{ t('training_core.pipelines.state', '状态') }}</th><th>{{ t('training_core.pipelines.runPage.duration', '耗时') }}</th><th>{{ t('training_core.pipelines.jobId', '关联任务') }}</th><th>{{ t('training_core.pipelines.attempt', '尝试') }}</th><th>{{ t('training_core.pipelines.runPage.output', '输出产物') }}</th></tr></thead><tbody><tr v-for="step in stepRuns" :key="step.step_run_id"><td class="training-pipeline-run-detail__step-name"><strong>{{ step.step_name || step.step_key }}</strong><span v-if="step.step_key !== step.step_name">{{ step.step_key }}</span><small v-if="step.error_message" class="text-error" :title="step.error_message"><v-icon size="12" class="mr-1">mdi-information-outline</v-icon>{{ step.error_message }}</small><button v-if="step.error_message" type="button" class="training-pipeline-run-detail__error-detail" @click="openStepErrorDetail(step)">{{ t('training_core.pipelines.runPage.viewErrorDetail', '查看详情') }}</button></td><td><v-chip :color="stateColor(step.state)" size="small" variant="tonal">{{ stateLabel(step.state) }}</v-chip></td><td>{{ formatDuration(step.duration_seconds) }}</td><td>{{ step.job_id ? t('training_core.pipelines.jobCreated', '已创建') : t('training_core.pipelines.noJob', '尚未创建') }}</td><td>{{ step.retry_attempt }} / {{ step.retry_limit ?? '—' }}</td><td><div v-if="artifactsForStep(step.step_id).length" class="training-pipeline-run-detail__output-list"><v-chip v-for="artifact in artifactsForStep(step.step_id)" :key="artifact.artifact_id" size="x-small" variant="tonal" :title="artifact.name">{{ artifact.name }}</v-chip></div><span v-else class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span></td></tr></tbody></v-table></div>
              <div v-else class="training-pipeline-run-detail__empty"><v-icon size="32">mdi-vector-polyline-remove</v-icon><span>{{ t('training_core.pipelines.noStepRuns', '暂无步骤运行记录') }}</span></div>
            </v-card-text>
          </v-card>
        </v-window-item>

        <v-window-item value="logs" :transition="false" :reverse-transition="false">
          <LogTail v-if="activeTab === 'logs' && activeJobId" :job-id="activeJobId" :finished="activeJobFinished" />
          <div v-else class="training-pipeline-run-detail__empty training-pipeline-run-detail__empty--large"><StateIllustration name="no-logs" :width="144" /><strong>{{ t('training_core.pipelines.runPage.noLogs', '暂无实时日志') }}</strong><span>{{ t('training_core.pipelines.runPage.noJobForLogs', '步骤尚未创建训练任务') }}</span></div>
        </v-window-item>

        <v-window-item value="events" :transition="false" :reverse-transition="false">
          <v-card variant="outlined" class="training-pipeline-run-detail__surface-card"><v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-timeline-clock-outline</v-icon>{{ t('training_core.pipelines.runPage.eventTimeline', '事件时间线') }}</v-card-title><v-divider /><v-card-text><PipelineRunEventTimeline :events="events" /></v-card-text></v-card>
        </v-window-item>

        <v-window-item value="artifacts" :transition="false" :reverse-transition="false">
          <v-card variant="outlined" class="training-pipeline-run-detail__surface-card"><v-card-title class="training-pipeline-run-detail__section-title"><v-icon class="me-2" size="20">mdi-package-variant-closed</v-icon>{{ t('training_core.pipelines.runPage.artifacts', '运行产物') }}<span class="text-caption text-medium-emphasis ms-2">{{ lineage?.artifacts.length || 0 }}</span></v-card-title><v-divider /><v-card-text><div v-if="lineage?.artifacts.length" class="training-pipeline-run-detail__artifact-list"><div v-for="artifact in lineage.artifacts" :key="artifact.artifact_id" class="training-pipeline-run-detail__artifact"><v-icon color="success" size="22">mdi-file-check-outline</v-icon><div class="min-width-0"><div class="text-body-2 font-weight-medium training-pipeline-run-detail__artifact-name" :title="artifact.name">{{ artifact.name }}</div><div class="text-caption text-medium-emphasis text-truncate">{{ artifactTypeLabel(artifact.artifact_type) }} · {{ formatArtifactSize(artifact.size_bytes) }} · {{ stepLabel(artifact.step_id) }}</div></div></div></div><div v-else class="training-pipeline-run-detail__empty training-pipeline-run-detail__empty--large"><StateIllustration name="no-artifacts" :width="144" /><strong>{{ t('training_core.pipelines.runPage.noArtifacts', '暂无运行产物') }}</strong><span>{{ t('training_core.pipelines.runPage.artifactsHint', '任务完成并产生可持久化输出后，产物会显示在这里。') }}</span></div></v-card-text></v-card>
        </v-window-item>
      </v-window>
    </template>

    <v-dialog v-model="errorDetailDialog" width="calc(100vw - 24px)" max-width="600">
      <v-card v-if="errorDetailStep" class="server-confirm-dialog" data-test="training-step-error-dialog">
        <v-card-title class="server-confirm-dialog__header"><v-icon color="error" size="24">mdi-alert-circle-outline</v-icon>{{ t('training_core.pipelines.runPage.stepErrorTitle', '步骤错误详情') }}</v-card-title>
        <v-divider />
        <v-card-text><p class="training-pipeline-run-detail__error-detail-text">{{ errorDetailStep.error_message }}</p></v-card-text>
        <v-divider />
        <v-card-actions><v-spacer /><v-btn class="server-confirm-dialog__confirm" color="error" variant="flat" @click="errorDetailDialog = false">{{ t('training_core.common.actions.close', '关闭') }}</v-btn></v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import LogTail from './components/LogTail.vue'
import PipelineRunEventTimeline from './components/PipelineRunEventTimeline.vue'
import { isPipelineContractError, parsePipelineLineage, parsePipelineRunDetail, parsePipelineRunTrigger } from './composables/pipelineParsers.ts'
import { buildPipelineRunLifecycleItems, selectActivePipelineJobId } from './composables/pipelineRunPresentation.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { useTrainingPolling } from './composables/useTrainingPolling.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import type { PipelineLineage, PipelineRunDetail, PipelineRunGpuRequest, PipelineRunReference, PipelineRunState, PipelineStepRunDetail } from './types/pipeline.ts'

const props = defineProps<{ runId: string }>()
const router = useRouter()
const route = useRoute()
const { apiCall, confirm, hasPermission, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()
const run = ref<PipelineRunDetail | null>(null)
const lineage = ref<PipelineLineage | null>(null)
function routeTab(): string {
  return typeof route.query.tab === 'string' && ['overview', 'steps', 'logs', 'events', 'artifacts'].includes(route.query.tab)
    ? route.query.tab : 'overview'
}
const activeTab = ref(routeTab())
watch(() => route.query.tab, () => { activeTab.value = routeTab() })
watch(activeTab, value => {
  if (value === routeTab()) return
  const query = { ...route.query }
  if (value === 'overview') delete query.tab
  else query.tab = value
  void router.push({ query, hash: route.hash })
})
const loading = ref(false)
const pageError = ref('')
const pageErrorRetryable = ref(true)
const pollingError = ref('')
const lineageError = ref('')
const lineageLoading = ref(false)
const cancelling = ref(false)
const rerunning = ref(false)
const errorDetailDialog = ref(false)
const errorDetailStep = ref<PipelineStepRunDetail | null>(null)
const canRun = computed(() => hasPermission('plugin.training-core.pipeline.run'))
const terminalStates = new Set(['completed', 'succeeded', 'failed', 'cancelled', 'skipped'])

const { cancel: cancelPolling, schedule: schedulePolling } = useTrainingPolling(
  async () => { await loadRun({ fromPolling: true }) },
  { baseDelayMs: 10_000, maxDelayMs: 60_000 },
)

const stepRuns = computed(() => run.value?.steps || [])
const activeJobId = computed(() => selectActivePipelineJobId(stepRuns.value))
const activeJobFinished = computed(() => terminalStates.has(stepRuns.value.find(step => step.job_id === activeJobId.value)?.state || ''))
const isRunning = computed(() => Boolean(run.value && !terminalStates.has(run.value.state)))
const lifecycleItems = computed(() => buildPipelineRunLifecycleItems(stepRuns.value, [
    { key: 'pending', label: t('training_core.pipelines.states.pending', '等待执行'), state: 'pending', time: null },
    { key: 'dispatching', label: t('training_core.pipelines.states.dispatching', '正在调度'), state: 'dispatching', time: null },
    { key: 'running', label: t('training_core.pipelines.states.running', '运行中'), state: 'running', time: null },
    { key: 'completed', label: t('training_core.pipelines.states.completed', '已完成'), state: 'completed', time: null },
  ]))
const inputGroups = computed<Array<{ key: string; label: string; items: PipelineRunReference[] }>>(() => [
  { key: 'environment', label: t('training_core.pipelines.runPage.environment', '环境'), items: run.value?.inputs?.environments || [] },
  { key: 'dataset', label: t('training_core.pipelines.runPage.dataset', '数据集'), items: run.value?.inputs?.datasets || [] },
])

interface RunEvent { id: string; label: string; time: string | null; icon: string }
const events = computed<RunEvent[]>(() => {
  if (!run.value) return []
  const result: RunEvent[] = []
  if (run.value.created_at) result.push({ id: 'created', label: t('training_core.pipelines.runPage.started', '流水线运行已启动'), time: run.value.created_at, icon: 'mdi-play-circle-outline' })
  for (const step of stepRuns.value) {
    if (step.started_at) result.push({ id: step.step_run_id + '-started', label: t('training_core.pipelines.runPage.stepStarted', '节点“{name}”开始执行', { name: step.step_name || step.step_key }), time: step.started_at, icon: 'mdi-play-outline' })
    if (step.finished_at) result.push({ id: step.step_run_id + '-finished', label: t('training_core.pipelines.runPage.stepFinished', '节点“{name}”执行结束', { name: step.step_name || step.step_key }), time: step.finished_at, icon: step.state === 'failed' ? 'mdi-alert-circle-outline' : 'mdi-check-circle-outline' })
  }
  if (run.value.finished_at) result.push({ id: 'finished', label: t('training_core.pipelines.runPage.finished', '流水线运行已结束'), time: run.value.finished_at, icon: stateIcon(run.value.state) })
  return result.sort((left, right) => (left.time || '').localeCompare(right.time || ''))
})
function stateColor(state: PipelineRunState | undefined): string {
  return { pending: 'grey', waiting_deps: 'grey', dispatching: 'info', running: 'info', completed: 'success', succeeded: 'success', failed: 'error', cancelled: 'warning', skipped: 'grey' }[state || ''] || 'grey'
}
function stateLabel(state: PipelineRunState | undefined): string {
  const labels: Record<string, string> = {
    pending: t('training_core.pipelines.states.pending', '等待执行'),
    waiting_deps: t('training_core.pipelines.states.waitingDeps', '等待依赖'),
    dispatching: t('training_core.pipelines.states.dispatching', '正在调度'),
    running: t('training_core.pipelines.states.running', '运行中'),
    completed: t('training_core.pipelines.states.completed', '已完成'),
    succeeded: t('training_core.pipelines.states.completed', '已完成'),
    failed: t('training_core.pipelines.states.failed', '失败'),
    cancelled: t('training_core.pipelines.states.cancelled', '已取消'),
    skipped: t('training_core.pipelines.states.skipped', '已跳过'),
  }
  return state ? labels[state] || t('training_core.pipelines.states.unknown', '未知状态') : t('training_core.common.loading', '加载中')
}
function triggerModeLabel(mode: 'manual' | undefined): string {
  return mode === 'manual' ? t('training_core.pipelines.triggerManual', '手动') : t('training_core.common.empty', '-')
}
function openStepErrorDetail(step: PipelineStepRunDetail): void {
  errorDetailStep.value = step
  errorDetailDialog.value = true
  // 弹窗展示期间步骤仍为非终态（dispatching/running 时 error 可能随运行推进
  // 被清空或变化）：复用页面级共享轮询客户端刷新，终态立即停止。
  if (!terminalStates.has(step.state)) schedulePolling(true)
}
function stateIcon(state: PipelineRunState | undefined): string {
  if (state === 'completed' || state === 'succeeded') return 'mdi-check-circle'
  if (state === 'failed') return 'mdi-alert-circle'
  if (state === 'cancelled' || state === 'skipped') return 'mdi-minus-circle-outline'
  if (state === 'running' || state === 'dispatching') return 'mdi-progress-clock'
  return 'mdi-clock-outline'
}
function lifecycleClass(item: { state: PipelineRunState }): string {
  if (item.state === 'failed' || item.state === 'cancelled') return 'training-pipeline-run-detail__lifecycle-item--error'
  if (item.state === 'running' || item.state === 'dispatching') return 'training-pipeline-run-detail__lifecycle-item--active'
  if (item.state === 'completed' || item.state === 'succeeded') return 'training-pipeline-run-detail__lifecycle-item--done'
  return ''
}
function lifecycleIcon(item: { state: PipelineRunState }): string {
  return stateIcon(item.state)
}
function formatLifecycleTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}
function formatTime(value: string | null | undefined): string {
  if (!value) return t('training_core.common.empty', '-')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}
function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return t('training_core.common.empty', '-')
  const normalized = Math.max(0, Math.round(seconds))
  if (normalized < 60) return t('training_core.pipelines.runPage.seconds', '{value} 秒', { value: normalized })
  const minutes = Math.floor(normalized / 60)
  const remaining = normalized % 60
  return remaining ? t('training_core.pipelines.runPage.minutesSeconds', '{minutes} 分 {seconds} 秒', { minutes, seconds: remaining }) : t('training_core.pipelines.runPage.minutes', '{value} 分钟', { value: minutes })
}
function formatGpuRequest(request: PipelineRunGpuRequest): string {
  return t('training_core.pipelines.runPage.gpuValue', '{vendor} · {count} 卡 · 最低 {memory} GiB', { vendor: request.vendor || t('training_core.pipelines.runPage.anyVendor', '任意厂商'), count: request.count, memory: request.min_memory_gb })
}
function referenceIcon(groupKey: string): string {
  return {
    environment: 'mdi-flask-outline',
    dataset: 'mdi-database-outline',
    code: 'mdi-source-branch',
    secret: 'mdi-key-outline',
  }[groupKey] || 'mdi-link-variant'
}
function stepLabel(stepId: string): string {
  const node = lineage.value?.nodes.find(item => item.id === stepId)
  return node?.name || node?.step_key || t('training_core.common.empty', '-')
}
function artifactTypeLabel(artifactType: string): string {
  const labels: Record<string, string> = {
    checkpoint: t('training_core.runDetail.artifactKinds.checkpoint', 'Checkpoint'),
    model: t('training_core.runDetail.artifactKinds.model', '模型'),
    metric: t('training_core.runDetail.artifactKinds.metric', '指标'),
    log: t('training_core.runDetail.artifactKinds.log', '日志'),
    tensorboard: t('training_core.runDetail.artifactKinds.tensorboard', 'TensorBoard'),
    archive: t('training_core.runDetail.artifactKinds.archive', '归档'),
    other: t('training_core.runDetail.artifactKinds.other', '其他'),
  }
  return labels[artifactType] || t('training_core.runDetail.artifactKinds.unknown', '产物')
}
function formatArtifactSize(sizeBytes: number): string {
  const bytes = Math.max(0, sizeBytes)
  const units = [
    { divisor: 1024 ** 3, unit: 'GiB' },
    { divisor: 1024 ** 2, unit: 'MiB' },
    { divisor: 1024, unit: 'KiB' },
  ]
  const selected = units.find(item => bytes >= item.divisor)
  if (!selected) return t('training_core.pipelines.runPage.sizeValue', '{value} {unit}', { value: bytes, unit: 'B' })
  const value = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(bytes / selected.divisor)
  return t('training_core.pipelines.runPage.sizeValue', '{value} {unit}', { value, unit: selected.unit })
}
function artifactsForStep(stepId: string) {
  return lineage.value?.artifacts.filter(artifact => artifact.step_id === stepId) || []
}
async function loadRun(options: { fromPolling?: boolean } = {}): Promise<void> {
  if (!options.fromPolling) {
    loading.value = true
    pageError.value = ''
    pageErrorRetryable.value = true
    pollingError.value = ''
    lineageError.value = ''
  }
  try {
    const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.pipelines.runDetail(props.runId)), { silent: true })
    if (response === null) throw new Error('run')
    const parsed = parsePipelineRunDetail(response)
    run.value = parsed
    pollingError.value = ''
    await loadLineage(parsed.pipeline_id)
    schedulePolling(!terminalStates.has(parsed.state))
  } catch (err: unknown) {
    if (options.fromPolling && run.value) {
      pollingError.value = t('training_core.pipelines.runPage.pollingUnavailable', '实时状态暂时不可用，页面保留最近一次数据。请点击刷新重试。')
    } else if (!options.fromPolling) {
      const status = trainingApiErrorStatus(err)
      if (status === 404) {
        pageError.value = t('training_core.pipelines.runPage.runNotFound', '该运行不存在或已被删除。')
        pageErrorRetryable.value = false
      } else if (status === 403) {
        pageError.value = t('training_core.pipelines.runPage.runForbidden', '你没有权限访问该运行。')
        pageErrorRetryable.value = false
      } else if (isPipelineContractError(err)) {
        const hint = t('training_core.pipelines.contractMismatchHint', '请联系管理员检查训练插件前后端版本是否一致。')
        pageError.value = `${err.message}（${hint}）`
        pageErrorRetryable.value = false
      } else {
        pageError.value = t('training_core.pipelines.runPage.loadFailed', '无法加载流水线运行详情，请重试。')
        pageErrorRetryable.value = true
      }
    }
    cancelPolling()
  } finally {
    if (!options.fromPolling) loading.value = false
  }
}
async function loadLineage(pipelineId: string): Promise<void> {
  lineageLoading.value = true
  lineageError.value = ''
  try {
    const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.pipelines.lineage(pipelineId, { run_id: props.runId })), { silent: true })
    if (response === null) throw new Error('lineage')
    lineage.value = parsePipelineLineage(response)
  } catch {
    lineage.value = null
    lineageError.value = t('training_core.pipelines.runPage.lineageLoadFailed', '运行血缘暂时无法加载，请重试。')
  } finally {
    lineageLoading.value = false
  }
}
async function retryLineage(): Promise<void> {
  if (!run.value || lineageLoading.value) return
  await loadLineage(run.value.pipeline_id)
}
async function cancelRun(): Promise<void> {
  if (!run.value || !await confirm(t('training_core.common.confirmAction', '确认操作'), t('training_core.pipelines.confirmCancel', '确认取消此运行？'), 'warning')) return
  cancelling.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.pipelines.runCancel(props.runId), {}))
    showSuccess(t('training_core.pipelines.cancelSuccess', '运行已取消'))
    await loadRun()
  } finally { cancelling.value = false }
}
async function rerunRun(): Promise<void> {
  const currentRun = run.value
  if (!currentRun || !await confirm(t('training_core.common.confirmAction', '确认操作'), t('training_core.pipelines.runPage.confirmRerun', '确定重新运行“{name}”吗？', { name: currentRun.pipeline_name }), 'primary')) return
  rerunning.value = true
  try {
    const response = await apiCall<unknown>(client => client.post(trainingEndpoints.pipelines.run(currentRun.pipeline_id), currentRun.experiment_id ? { experiment_id: currentRun.experiment_id } : {}))
    if (response === null) throw new Error('rerun')
    const trigger = parsePipelineRunTrigger(response)
    showSuccess(t('training_core.pipelines.runPage.rerunSuccess', '已创建新的运行'))
    await router.push(`/plugins/training-core/pipeline-runs/${trigger.run_id}`)
  } finally { rerunning.value = false }
}
const { goBack: navigateBack } = useTrainingPageBack({
  fallback: () => run.value?.project_id
    ? `/plugins/training-core/projects/${run.value.project_id}/pipelines`
    : '/plugins/training-core/projects',
})

function goToPipelines(): void {
  if (run.value?.project_id) {
    void router.push(`/plugins/training-core/projects/${run.value.project_id}/pipelines`)
    return
  }
  goBack()
}

function goBack(): void {
  void navigateBack()
}

onMounted(() => { void loadRun() })
</script>

<style scoped>
.training-pipeline-run-detail { overflow-x: hidden; color: rgb(var(--v-theme-on-background)); }
.training-pipeline-run-detail__loading { min-height: 360px; display: flex; align-items: center; justify-content: center; gap: 12px; color: rgb(var(--v-theme-on-surface-variant)); }
.training-pipeline-run-detail__header { margin-bottom: 16px; }
.training-pipeline-run-detail__breadcrumb { display: flex; align-items: center; min-width: 0; margin-bottom: 10px; color: rgb(var(--v-theme-on-surface-variant)); font-size: .8125rem; }
.training-pipeline-run-detail__breadcrumb-link { color: rgb(var(--v-theme-primary)); cursor: pointer; font: inherit; }
.training-pipeline-run-detail__hero { display: flex; align-items: flex-start; justify-content: space-between; gap: 20px; }
.training-pipeline-run-detail__title { margin: 2px 0 8px; color: rgb(var(--v-theme-on-background)); font-size: clamp(1.25rem, 2vw, 1.75rem); line-height: 1.25; overflow-wrap: anywhere; }
.training-pipeline-run-detail__meta, .training-pipeline-run-detail__actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.training-pipeline-run-detail__actions { justify-content: flex-end; flex-shrink: 0; }
.training-pipeline-run-detail__mobile-menu { display: none; }
.training-pipeline-run-detail__lifecycle { padding: 16px 20px; margin-bottom: 16px; border: 1px solid rgb(var(--v-theme-outline-variant)); border-radius: 10px; background: rgb(var(--v-theme-surface)); }
/* 生命周期横条：节点数少时均分撑满；节点多（如 12 步）时每个节点保留
   最小可读宽度，超出卡片宽度在容器内横向滚动，避免标签被压成单字竖排。 */
.training-pipeline-run-detail__lifecycle-list { display: flex; align-items: stretch; gap: 0; min-width: 0; padding: 0; margin: 0; list-style: none; overflow-x: auto; }
.training-pipeline-run-detail__lifecycle-item { display: grid; grid-template-columns: minmax(0, 1fr) 26px; flex: 1 1 0; align-items: center; min-width: 180px; color: rgb(var(--v-theme-on-surface-variant)); }
.training-pipeline-run-detail__lifecycle-card { display: flex; align-items: center; min-width: 0; min-height: 70px; padding: 10px 12px; gap: 10px; border: 1px solid rgb(var(--v-theme-outline-variant)); border-radius: 8px; background: rgb(var(--v-theme-surface)); }
.training-pipeline-run-detail__lifecycle-connector { justify-self: center; color: rgb(var(--v-theme-outline)); }
.training-pipeline-run-detail__lifecycle-node { z-index: 1; display: grid; width: 32px; height: 32px; flex: 0 0 32px; place-items: center; border: 1px solid rgb(var(--v-theme-outline)); border-radius: 50%; background: rgb(var(--v-theme-surface)); }
.training-pipeline-run-detail__lifecycle-label { display: block; width: 100%; min-width: 0; max-width: 100%; overflow: visible; overflow-wrap: anywhere; text-overflow: clip; white-space: normal; }
.training-pipeline-run-detail__lifecycle-copy { display: flex; width: 100%; max-width: 100%; flex-direction: column; min-width: 0; gap: 2px; }
.training-pipeline-run-detail__lifecycle-meta { display: flex; width: 100%; max-width: 100%; flex-wrap: wrap; align-items: baseline; min-width: 0; gap: 2px 6px; color: rgb(var(--v-theme-on-surface-variant)); font-size: .68rem; line-height: 1.25; overflow: visible; text-overflow: clip; white-space: normal; }
.training-pipeline-run-detail__lifecycle-state, .training-pipeline-run-detail__lifecycle-time { display: block; min-width: 0; max-width: 100%; overflow: visible; overflow-wrap: anywhere; text-overflow: clip; white-space: normal; word-break: break-word; }
.training-pipeline-run-detail__lifecycle-time { margin-left: 0; }
.training-pipeline-run-detail__lifecycle-item--done { color: rgb(var(--v-theme-success)); }
.training-pipeline-run-detail__lifecycle-item--active { color: rgb(var(--v-theme-primary)); }
.training-pipeline-run-detail__lifecycle-item--done .training-pipeline-run-detail__lifecycle-card { border-color: rgba(var(--v-theme-success), .48); background: rgba(var(--v-theme-success), .08); }
.training-pipeline-run-detail__lifecycle-item--active .training-pipeline-run-detail__lifecycle-card { border-color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .08); }
.training-pipeline-run-detail__lifecycle-item--done .training-pipeline-run-detail__lifecycle-node { color: rgb(var(--v-theme-on-success)); border-color: rgb(var(--v-theme-success)); background: rgba(var(--v-theme-success), 0.12); }
.training-pipeline-run-detail__lifecycle-item--active .training-pipeline-run-detail__lifecycle-node { color: rgb(var(--v-theme-on-primary)); border-color: rgb(var(--v-theme-primary)); background: rgb(var(--v-theme-primary)); }
.training-pipeline-run-detail__lifecycle-item--error { color: rgb(var(--v-theme-error)); }
.training-pipeline-run-detail__lifecycle-item--error .training-pipeline-run-detail__lifecycle-card { border-color: rgba(var(--v-theme-error), .48); background: rgba(var(--v-theme-error), .08); }
.training-pipeline-run-detail__lifecycle-item--error .training-pipeline-run-detail__lifecycle-node { color: rgb(var(--v-theme-on-error)); border-color: rgb(var(--v-theme-error)); background: rgb(var(--v-theme-error)); }
.training-pipeline-run-detail__tabs { border-bottom: 1px solid rgb(var(--v-theme-outline-variant)); }
.training-pipeline-run-detail__window { padding-top: 16px; }
.training-pipeline-run-detail__overview-grid { display: grid; grid-template-columns: minmax(0, .92fr) minmax(360px, 1.08fr); gap: 16px; }
.training-pipeline-run-detail__main-column, .training-pipeline-run-detail__side-column { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.training-pipeline-run-detail__surface-card { overflow: hidden; background: rgb(var(--v-theme-surface)); }
.training-pipeline-run-detail__section-title { display: flex; align-items: center; min-height: 52px; color: rgb(var(--v-theme-on-surface)); font-size: .98rem; }
.training-pipeline-run-detail__execution-content { padding: 18px 20px 20px; }
.training-pipeline-run-detail__execution-layout { display: grid; grid-template-columns: minmax(0, .95fr) minmax(0, 1.15fr) minmax(0, 1fr); gap: 20px; }
.training-pipeline-run-detail__execution-section { min-width: 0; }
.training-pipeline-run-detail__subsection-title { display: flex; align-items: center; min-height: 28px; padding-bottom: 8px; margin: 0; color: rgb(var(--v-theme-on-surface)); font-size: .84rem; font-weight: 600; }
.training-pipeline-run-detail__step-lifecycle-list { position: relative; display: flex; flex-direction: column; gap: 8px; padding: 2px 0 0; margin: 0; list-style: none; }
.training-pipeline-run-detail__step-lifecycle-item { position: relative; display: grid; grid-template-columns: 24px minmax(0, 1fr); align-items: center; gap: 7px; min-width: 0; color: rgb(var(--v-theme-on-surface-variant)); }
.training-pipeline-run-detail__step-lifecycle-item:not(:last-child)::after { position: absolute; top: 24px; left: 11px; width: 1px; height: calc(100% + 8px); content: ''; background: rgb(var(--v-theme-outline-variant)); }
.training-pipeline-run-detail__step-lifecycle-node { z-index: 1; display: grid; width: 24px; height: 24px; place-items: center; border: 1px solid rgb(var(--v-theme-outline)); border-radius: 50%; background: rgb(var(--v-theme-surface)); }
.training-pipeline-run-detail__step-lifecycle-item--done { color: rgb(var(--v-theme-success)); }
.training-pipeline-run-detail__step-lifecycle-item--active { color: rgb(var(--v-theme-primary)); }
.training-pipeline-run-detail__step-lifecycle-item--error { color: rgb(var(--v-theme-error)); }
.training-pipeline-run-detail__step-lifecycle-item--done .training-pipeline-run-detail__step-lifecycle-node { color: rgb(var(--v-theme-on-success)); border-color: rgb(var(--v-theme-success)); background: rgb(var(--v-theme-success)); }
.training-pipeline-run-detail__step-lifecycle-item--active .training-pipeline-run-detail__step-lifecycle-node { color: rgb(var(--v-theme-on-primary)); border-color: rgb(var(--v-theme-primary)); background: rgb(var(--v-theme-primary)); }
.training-pipeline-run-detail__step-lifecycle-item--error .training-pipeline-run-detail__step-lifecycle-node { color: rgb(var(--v-theme-on-error)); border-color: rgb(var(--v-theme-error)); background: rgb(var(--v-theme-error)); }
.training-pipeline-run-detail__step-lifecycle-item strong { display: block; min-width: 0; color: currentColor; font-size: .82rem; overflow-wrap: anywhere; }
.training-pipeline-run-detail__step-lifecycle-item .training-pipeline-run-detail__lifecycle-meta { display: flex; flex-wrap: wrap; overflow: visible; color: rgb(var(--v-theme-on-surface-variant)); font-size: .7rem; text-overflow: clip; white-space: normal; }
.training-pipeline-run-detail__overview-bottom-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.training-pipeline-run-detail__summary-list { display: grid; gap: 12px; padding: 0; margin: 0; }
.training-pipeline-run-detail__summary-list > div { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; min-width: 0; }
.training-pipeline-run-detail__summary-list dt { flex: 0 0 auto; color: rgb(var(--v-theme-on-surface-variant)); font-size: .75rem; }
.training-pipeline-run-detail__summary-list dd { min-width: 0; padding: 0; margin: 0; color: rgb(var(--v-theme-on-surface)); font-size: .82rem; overflow-wrap: anywhere; text-align: right; }
.training-pipeline-run-detail__overview-step-list { display: flex; flex-direction: column; }
.training-pipeline-run-detail__overview-step-row { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; align-items: center; gap: 10px; min-height: 48px; padding: 7px 14px; border-bottom: 1px solid rgb(var(--v-theme-outline-variant)); }
.training-pipeline-run-detail__overview-step-row:last-child { border-bottom: 0; }
.training-pipeline-run-detail__overview-step-row strong { color: rgb(var(--v-theme-on-surface)); font-size: .82rem; }
.training-pipeline-run-detail__overview-step-row small { display: block; overflow: hidden; font-size: .7rem; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-run-detail__state-banner { display: flex; align-items: center; gap: 12px; padding: 14px; border-radius: 8px; background: rgb(var(--v-theme-surface-variant)); }
.training-pipeline-run-detail__state-icon { display: grid; width: 44px; height: 44px; flex: 0 0 44px; place-items: center; border-radius: 50%; }
.training-pipeline-run-detail__state-icon--info { color: rgb(var(--v-theme-on-primary)); background: rgb(var(--v-theme-primary)); }
.training-pipeline-run-detail__state-icon--success { color: rgb(var(--v-theme-on-success)); background: rgb(var(--v-theme-success)); }
.training-pipeline-run-detail__state-icon--error { color: rgb(var(--v-theme-on-error)); background: rgb(var(--v-theme-error)); }
.training-pipeline-run-detail__state-icon--warning { color: rgb(var(--v-theme-on-warning)); background: rgb(var(--v-theme-warning)); }
.training-pipeline-run-detail__state-icon--grey { color: rgb(var(--v-theme-on-surface-variant)); background: rgb(var(--v-theme-surface-variant)); }
.training-pipeline-run-detail__metadata-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; padding: 16px 0 0; margin: 0; }
.training-pipeline-run-detail__metadata-grid dt, .training-pipeline-run-detail__input-row dt { color: rgb(var(--v-theme-on-surface-variant)); font-size: .75rem; }
.training-pipeline-run-detail__metadata-grid dd { margin: 4px 0 0; color: rgb(var(--v-theme-on-surface)); font-size: .875rem; overflow-wrap: anywhere; }
.training-pipeline-run-detail__input-list { padding: 0; margin: 0; }
.training-pipeline-run-detail__input-row { display: grid; grid-template-columns: minmax(56px, .55fr) minmax(0, 1.45fr); gap: 8px; align-items: start; padding: 8px 0; border-bottom: 1px solid rgb(var(--v-theme-outline-variant)); }
.training-pipeline-run-detail__input-row:last-child { border-bottom: 0; }
.training-pipeline-run-detail__input-row dd { min-width: 0; padding: 0; margin: 0; }
.training-pipeline-run-detail__reference-list { display: grid; gap: 8px; min-width: 0; }
.training-pipeline-run-detail__reference-item { display: grid; grid-template-columns: 20px minmax(0, 1fr); gap: 8px; align-items: start; min-width: 0; }
.training-pipeline-run-detail__reference-copy { display: grid; min-width: 0; gap: 2px; }
.training-pipeline-run-detail__reference-value { display: -webkit-box; min-width: 0; overflow: hidden; color: rgb(var(--v-theme-on-surface)); overflow-wrap: anywhere; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }
.training-pipeline-run-detail__reference-context { min-width: 0; overflow: hidden; color: rgb(var(--v-theme-on-surface-variant)); font-size: .68rem; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-run-detail__code-value { color: rgb(var(--v-theme-primary)); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow-wrap: anywhere; }
.training-pipeline-run-detail__entrypoint-summary { display: flex; align-items: baseline; min-width: 0; gap: 8px; }
.training-pipeline-run-detail__entrypoint-summary code { min-width: 0; overflow: hidden; color: rgb(var(--v-theme-primary)); font: inherit; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-run-detail__resource-list, .training-pipeline-run-detail__artifact-list, .training-pipeline-run-detail__event-list { display: flex; flex-direction: column; gap: 10px; }
.training-pipeline-run-detail__resource-row, .training-pipeline-run-detail__artifact { display: flex; align-items: center; gap: 10px; min-width: 0; padding: 10px; border: 1px solid rgb(var(--v-theme-outline-variant)); border-radius: 8px; background: rgb(var(--v-theme-surface-variant)); }
.training-pipeline-run-detail__artifact { align-items: flex-start; }
.training-pipeline-run-detail__artifact-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-run-detail__output-list { display: flex; flex-wrap: wrap; gap: 4px; max-width: 240px; }
.training-pipeline-run-detail__output-list :deep(.v-chip) { max-width: 220px; }
.training-pipeline-run-detail__output-list :deep(.v-chip__content) { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-run-detail__event { display: flex; align-items: flex-start; gap: 12px; }
.training-pipeline-run-detail__event-marker { display: grid; width: 28px; height: 28px; flex: 0 0 28px; place-items: center; color: rgb(var(--v-theme-primary)); border: 1px solid rgb(var(--v-theme-outline-variant)); border-radius: 50%; background: rgb(var(--v-theme-surface-variant)); }
.training-pipeline-run-detail__empty { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px; min-height: 110px; color: rgb(var(--v-theme-on-surface-variant)); text-align: center; }
.training-pipeline-run-detail__empty--large { min-height: 260px; }
.training-pipeline-run-detail__empty--log { min-height: 210px; padding: 20px; }
.training-pipeline-run-detail__table-wrap { overflow-x: auto; }
.training-pipeline-run-detail__step-table { min-width: 760px; }
.training-pipeline-run-detail__step-table th { color: rgb(var(--v-theme-on-surface-variant)) !important; font-size: .75rem; font-weight: 600; white-space: nowrap; }
.training-pipeline-run-detail__step-name { min-width: 190px; }
.training-pipeline-run-detail__step-name strong, .training-pipeline-run-detail__step-name span, .training-pipeline-run-detail__step-name small { display: block; max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-run-detail__step-name span, .training-pipeline-run-detail__step-name small { margin-top: 2px; color: rgb(var(--v-theme-on-surface-variant)); font-size: .75rem; }
.training-pipeline-run-detail__error-detail { margin-top: 4px; padding: 0; border: 0; background: none; color: rgb(var(--v-theme-primary)); cursor: pointer; font: inherit; font-size: .75rem; }
.training-pipeline-run-detail__error-detail:hover { color: rgb(var(--v-theme-primary)); opacity: .8; }
.training-pipeline-run-detail__error-detail-text { margin: 0; color: rgb(var(--v-theme-on-surface)); font-size: .8125rem; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
:deep(.v-btn) { text-transform: none; }
@media (min-width: 1440px) {
  .training-pipeline-run-detail__overview-grid {
    grid-template-columns: repeat(4, minmax(0, 1fr));
    grid-template-areas: 'execution execution logs logs' 'summary timeline steps steps';
    align-items: stretch;
  }
  .training-pipeline-run-detail__main-column,
  .training-pipeline-run-detail__side-column,
  .training-pipeline-run-detail__overview-bottom-grid { display: contents; }
  .training-pipeline-run-detail__execution-card { grid-area: execution; }
  .training-pipeline-run-detail__logs-card { grid-area: logs; }
  .training-pipeline-run-detail__summary-card { grid-area: summary; }
  .training-pipeline-run-detail__timeline-card { grid-area: timeline; }
  .training-pipeline-run-detail__steps-card { grid-area: steps; }
}
@media (min-width: 1440px) and (max-width: 1599px) {
  .training-pipeline-run-detail__execution-layout { grid-template-columns: minmax(150px, .85fr) minmax(0, 1.15fr); gap: 16px; }
  .training-pipeline-run-detail__execution-layout > :last-child { grid-column: 2; }
}
@media (max-width: 1439px) {
  .training-pipeline-run-detail__overview-grid {
    grid-template-columns: minmax(0, 1.28fr) minmax(280px, .72fr);
    grid-template-areas: 'execution summary' 'logs timeline' 'steps steps';
    align-items: start;
  }
  .training-pipeline-run-detail__main-column,
  .training-pipeline-run-detail__side-column,
  .training-pipeline-run-detail__overview-bottom-grid { display: contents; }
  .training-pipeline-run-detail__execution-card { grid-area: execution; }
  .training-pipeline-run-detail__summary-card { grid-area: summary; }
  .training-pipeline-run-detail__logs-card { grid-area: logs; }
  .training-pipeline-run-detail__timeline-card { grid-area: timeline; }
  .training-pipeline-run-detail__steps-card { grid-area: steps; }
  .training-pipeline-run-detail__execution-layout { grid-template-columns: minmax(150px, .85fr) minmax(0, 1.15fr); gap: 16px; }
  .training-pipeline-run-detail__execution-layout > :last-child { grid-column: 2; }
  .training-pipeline-run-detail__resource-list { gap: 6px; }
  .training-pipeline-run-detail__resource-row { padding: 6px 8px; }
  .training-pipeline-run-detail__resource-row > .min-width-0 { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
  .training-pipeline-run-detail__resource-row .text-body-2 { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .training-pipeline-run-detail__resource-row .text-caption { flex: 0 0 auto; white-space: nowrap; }
}
@media (max-width: 760px) {
  .training-pipeline-run-detail__hero { flex-direction: row; align-items: flex-start; }
  .training-pipeline-run-detail__hero > .min-width-0 { flex: 1 1 auto; }
  .training-pipeline-run-detail__actions { width: auto; flex-shrink: 0; justify-content: flex-start; }
  .training-pipeline-run-detail__desktop-action { display: none; }
  .training-pipeline-run-detail__mobile-menu { display: inline-flex; }
  .training-pipeline-run-detail__lifecycle { overflow-x: auto; padding: 14px 12px; }
  .training-pipeline-run-detail__lifecycle-list { width: max-content; min-width: 720px; }
  .training-pipeline-run-detail__lifecycle-item { flex: 0 0 144px; min-width: 0; grid-template-columns: minmax(0, 1fr) 24px; }
  .training-pipeline-run-detail__lifecycle-card { min-height: 100px; flex-direction: column; justify-content: center; gap: 4px; padding: 10px 6px; overflow: visible; text-align: center; }
  .training-pipeline-run-detail__lifecycle-copy { display: flex; width: 100%; align-items: center; overflow: visible; }
  .training-pipeline-run-detail__lifecycle-label { display: block; max-width: 100%; overflow: visible; text-overflow: clip; white-space: normal; overflow-wrap: anywhere; line-height: 1.2; text-align: center; }
  .training-pipeline-run-detail__lifecycle-meta { flex-direction: column; align-items: center; justify-content: center; overflow: visible; white-space: normal; line-height: 1.2; text-align: center; }
  .training-pipeline-run-detail__lifecycle-state, .training-pipeline-run-detail__lifecycle-time { display: block; max-width: 100%; overflow: visible; overflow-wrap: anywhere; text-overflow: clip; white-space: normal; word-break: break-word; }
  .training-pipeline-run-detail__overview-grid { display: flex; flex-direction: column; gap: 12px; }
  .training-pipeline-run-detail__main-column,
  .training-pipeline-run-detail__side-column,
  .training-pipeline-run-detail__overview-bottom-grid { display: contents; }
  .training-pipeline-run-detail__execution-card { display: contents; }
  .training-pipeline-run-detail__execution-card > .training-pipeline-run-detail__section-title,
  .training-pipeline-run-detail__execution-card > .v-divider { display: none; }
  .training-pipeline-run-detail__execution-content { display: contents; }
  .training-pipeline-run-detail__execution-layout { width: 100%; flex: 0 0 100%; }
  .training-pipeline-run-detail__execution-section,
  .training-pipeline-run-detail__logs-card,
  .training-pipeline-run-detail__summary-card,
  .training-pipeline-run-detail__timeline-card,
  .training-pipeline-run-detail__steps-card { width: 100%; max-width: 100%; }
  .training-pipeline-run-detail__execution-section { padding: 14px; border: 1px solid rgb(var(--v-theme-outline-variant)); border-radius: 10px; background: rgb(var(--v-theme-surface)); }
  .training-pipeline-run-detail__step-lifecycle-list { flex-direction: row; gap: 0; min-width: 600px; overflow-x: auto; padding: 4px 0 8px; }
  .training-pipeline-run-detail__step-lifecycle-item { display: flex; flex: 0 0 120px; flex-direction: column; align-items: center; gap: 5px; text-align: center; }
  .training-pipeline-run-detail__step-lifecycle-item:not(:last-child)::after { top: 17px; left: calc(50% + 15px); width: 90px; height: 1px; }
  .training-pipeline-run-detail__step-lifecycle-node { width: 28px; height: 28px; flex: 0 0 28px; }
  .training-pipeline-run-detail__step-lifecycle-item .training-pipeline-run-detail__lifecycle-copy { width: 100%; }
  .training-pipeline-run-detail__lifecycle-section { order: 1; }
  .training-pipeline-run-detail__logs-card { order: 2; }
  .training-pipeline-run-detail__input-section { order: 3; }
  .training-pipeline-run-detail__resource-section { order: 4; }
  .training-pipeline-run-detail__summary-card { order: 5; }
  .training-pipeline-run-detail__timeline-card { order: 6; }
  .training-pipeline-run-detail__steps-card { order: 7; }
  .training-pipeline-run-detail__execution-layout { grid-template-columns: minmax(0, 1fr); }
  .training-pipeline-run-detail__execution-layout > :last-child { grid-column: auto; }
}
@media (max-width: 440px) {
  .training-pipeline-run-detail__lifecycle { overflow-x: auto; }
  .training-pipeline-run-detail__lifecycle-list { display: flex; gap: 0; min-width: 720px; }
  .training-pipeline-run-detail__lifecycle-item { display: grid; flex: 0 0 144px; min-width: 0; }
  .training-pipeline-run-detail__lifecycle-connector { display: block; }
  .training-pipeline-run-detail__lifecycle-card { width: 100%; min-height: 100px; padding: 10px 6px; }
  .training-pipeline-run-detail__lifecycle-meta { gap: 2px; }
  .training-pipeline-run-detail__lifecycle-time { width: auto; }
  .training-pipeline-run-detail__meta { align-items: flex-start; flex-direction: column; }
  .training-pipeline-run-detail__metadata-grid { grid-template-columns: 1fr; gap: 12px; }
  .training-pipeline-run-detail__input-row { grid-template-columns: 88px minmax(0, 1fr); gap: 8px; }
  .training-pipeline-run-detail__section-title { min-height: 48px; padding-inline: 14px; }
  .training-pipeline-run-detail__surface-card :deep(.v-card-text) { padding: 14px; }
  /* Keep the execution lifecycle aligned with the P18 mobile rail.  Few
     nodes grow to fill the card; many nodes (e.g. 12-step pipelines) keep a
     minimum readable width and scroll horizontally instead of collapsing
     into one character per line. */
  .training-pipeline-run-detail__step-lifecycle-list { flex-direction: row; align-items: flex-start; gap: 0; min-width: 0; overflow-x: auto; padding: 4px 0 0; }
  .training-pipeline-run-detail__step-lifecycle-item { display: flex; flex: 1 1 0; flex-direction: column; align-items: center; min-width: 108px; gap: 5px; text-align: center; }
  .training-pipeline-run-detail__step-lifecycle-item:not(:last-child)::after { top: 17px; left: calc(50% + 15px); width: calc(100% - 30px); height: 1px; }
  .training-pipeline-run-detail__step-lifecycle-item .training-pipeline-run-detail__lifecycle-copy { width: 100%; align-items: center; padding-bottom: 0; }
  .training-pipeline-run-detail__step-lifecycle-item strong { width: 100%; overflow: visible; overflow-wrap: anywhere; text-align: center; text-overflow: clip; white-space: normal; }
  .training-pipeline-run-detail__step-lifecycle-item small { display: flex; width: 100%; flex-direction: column; flex-wrap: nowrap; align-items: center; gap: 2px; overflow: visible; text-align: center; text-overflow: clip; white-space: normal; line-height: 1.25; }
}
</style>
