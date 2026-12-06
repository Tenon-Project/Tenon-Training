<template>
  <v-card variant="outlined" class="unified-timeline-panel">
    <v-card-title
      class="unified-timeline-panel__header text-subtitle-1 d-flex align-center"
      :class="{ 'unified-timeline-panel__header--divided': !compact || events.length || hasActiveFilters || loadError }"
    >
      <v-icon icon="mdi-history" size="18" class="me-2 unified-timeline-panel__header-icon" />
      <span>{{ t('unifiedTimeline.title', '运行事件') }}</span>
      <span v-if="compact && loaded && !loadError && !loading && !events.length && !hasActiveFilters" class="text-caption text-medium-emphasis ms-3">{{ t('unifiedTimeline.noEvents') }}</span>
      <v-spacer />
      <v-btn
        color="default"
        rounded="lg"
        size="small"
        variant="tonal"
        prepend-icon="mdi-refresh"
        :loading="loading"
        :disabled="loading || loadingMore"
        @click="refresh"
      >
        {{ t('training_core.common.actions.refresh', '刷新') }}
      </v-btn>
    </v-card-title>

    <v-card-text v-if="!compact || events.length || hasActiveFilters || loadError" class="unified-timeline-panel__body">
      <v-alert v-if="loadError" type="warning" variant="tonal" density="compact" rounded="lg" class="mb-3">{{ t('unifiedTimeline.loadFailed') }}</v-alert>
      <div v-if="events.length > 0 || hasActiveFilters" class="unified-timeline-panel__filters mb-4">
        <v-row dense>
          <v-col cols="12" sm="6" md="3">
            <v-select
              v-model="filterSource"
              :items="sourceOptions"
              :label="t('unifiedTimeline.filterSource', '按来源过滤')"
              density="compact"
              variant="outlined"
              clearable
              hide-details
            />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-select
              v-model="filterStatus"
              :items="statusOptions"
              :label="t('unifiedTimeline.filterStatus', '按状态过滤')"
              density="compact"
              variant="outlined"
              clearable
              hide-details
            />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-select
              v-model="filterNodeUuid"
              :items="nodeOptions"
              :label="t('unifiedTimeline.filterNode', '按节点过滤')"
              density="compact"
              variant="outlined"
              clearable
              hide-details
            />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-select
              v-model="filterRank"
              :items="rankOptions"
              :label="t('unifiedTimeline.filterRank', '按 Rank 过滤')"
              density="compact"
              variant="outlined"
              clearable
              hide-details
            />
          </v-col>
        </v-row>
        <div class="unified-timeline-panel__filter-meta">
          <v-chip size="small" variant="tonal" color="grey">
            {{ t('unifiedTimeline.total', '总计') }}: {{ total }}
          </v-chip>
          <v-btn
            v-if="hasActiveFilters"
            color="default"
            rounded="lg"
            size="x-small"
            variant="text"
            prepend-icon="mdi-filter-remove-outline"
            @click="clearFilters"
          >
            {{ t('unifiedTimeline.clearFilters', '重置筛选') }}
          </v-btn>
        </div>
      </div>

      <v-timeline v-if="events.length > 0" density="compact" align="start" side="end" class="unified-timeline-panel__timeline">
        <v-timeline-item
          v-for="event in events"
          :key="event.id"
          :dot-color="statusColor(event.status)"
          size="x-small"
        >
          <template #opposite>
            <span class="unified-timeline-panel__time text-caption text-medium-emphasis">
              {{ formatTime(event.wall_time) }}
            </span>
          </template>
          <div class="unified-timeline-panel__item">
            <span v-if="event.wall_time" class="unified-timeline-panel__mobile-time text-caption text-medium-emphasis">
              {{ formatTime(event.wall_time) }}
            </span>
            <div class="unified-timeline-panel__item-head">
              <v-chip size="x-small" variant="tonal" :color="sourceColor(event.source)">
                {{ sourceLabel(event.source) }}
              </v-chip>
              <strong>{{ displayEventLabel(event) }}</strong>
              <span v-if="event.step !== null && event.step !== undefined" class="unified-timeline-panel__meta-chip">
                Step {{ event.step }}
              </span>
              <span v-if="event.node_uuid" class="unified-timeline-panel__meta-chip">
                {{ nodeLabel(event.node_uuid) }}
              </span>
              <span v-if="event.rank !== null && event.rank !== undefined" class="unified-timeline-panel__meta-chip">
                Rank {{ event.rank }}
              </span>
            </div>
            <div v-if="displayEventSummary(event)" class="text-body-2">{{ displayEventSummary(event) }}</div>
            <div v-if="displayEventActor(event.actor)" class="text-caption text-medium-emphasis mt-1">
              {{ t('unifiedTimeline.actor', '触发来源') }}：{{ displayEventActor(event.actor) }}
            </div>
          </div>
        </v-timeline-item>
      </v-timeline>

      <div v-else-if="loaded && !loadError && !loading" class="unified-timeline-panel__empty">
        <div class="unified-timeline-panel__empty-icon">
          <v-icon icon="mdi-timeline-clock-outline" size="24" />
        </div>
        <div class="text-body-2">{{ t('unifiedTimeline.noEvents', '暂无运行事件') }}</div>
      </div>

      <div v-if="nextCursor" class="text-center mt-3">
        <v-btn color="default" rounded="lg" variant="tonal" size="small" :loading="loadingMore" @click="loadMore">
          {{ t('unifiedTimeline.loadMore', '加载更多') }}
        </v-btn>
      </div>
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { classifyTimelineActor, isRawEventIdentifier } from './utils/timelinePresentation.ts'

interface TimelineEvent {
  id: string
  run_id: string | null
  job_id: string | null
  project_id: string
  experiment_id: string | null
  source: string
  event_type: string
  label: string
  status: string
  step: number | null
  node_uuid: string
  rank: number | null
  wall_time: string | null
  actor: string
  summary: string
  payload: Record<string, unknown>
  created_at: string | null
}

interface TimelineResponse {
  events: TimelineEvent[]
  next_cursor: string | null
  total: number
}

const props = defineProps<{
  projectId: string
  runId?: string
  jobId?: string
  compact?: boolean
}>()

const { t } = useTrainingI18n()
const { apiCall } = useTrainingApi()

const events = ref<TimelineEvent[]>([])
const loaded = ref(false)
const loadError = ref(false)
let readGeneration = 0
let activeReadController: AbortController | null = null
const loading = ref(false)
const nextCursor = ref<string | null>(null)
const total = ref(0)
const loadingMore = ref(false)
const filterSource = ref<string | null>(null)
const filterStatus = ref<string | null>(null)
const filterNodeUuid = ref<string | null>(null)
const filterRank = ref<number | null>(null)
const knownNodeUuids = ref<string[]>([])
const hasActiveFilters = computed(() => Boolean(
  filterSource.value || filterStatus.value || filterNodeUuid.value || filterRank.value !== null
))

function clearFilters(): void {
  filterSource.value = null
  filterStatus.value = null
  filterNodeUuid.value = null
  filterRank.value = null
}

const sourceOptions = computed(() => [
  { title: t('unifiedTimeline.sources.sdk', 'SDK'), value: 'sdk' },
  { title: t('unifiedTimeline.sources.tensorboard', 'TensorBoard'), value: 'tensorboard' },
  { title: t('unifiedTimeline.sources.runner', '运行环境'), value: 'runner' },
  { title: t('unifiedTimeline.sources.scheduler', '调度器'), value: 'scheduler' },
  { title: t('unifiedTimeline.sources.telemetry', '资源监控'), value: 'telemetry' },
  { title: t('unifiedTimeline.sources.checkpoint', 'Checkpoint'), value: 'checkpoint' },
])

const statusOptions = computed(() => [
  { title: t('unifiedTimeline.statuses.info', '信息'), value: 'info' },
  { title: t('unifiedTimeline.statuses.success', '成功'), value: 'success' },
  { title: t('unifiedTimeline.statuses.warning', '警告'), value: 'warning' },
  { title: t('unifiedTimeline.statuses.error', '错误'), value: 'error' },
  { title: t('unifiedTimeline.statuses.critical', '严重'), value: 'critical' },
])

const nodeOptions = computed(() => {
  const nodeIds = Array.from(new Set([
    ...knownNodeUuids.value,
    ...events.value.map(event => event.node_uuid).filter(value => Boolean(value)),
  ])).sort()
  return nodeIds.map((value, index) => ({
    title: t('unifiedTimeline.nodeReference', '节点 {index}', { index: index + 1 }),
    value,
  }))
})

const nodeLabels = computed(() => new Map(
  nodeOptions.value.map(option => [option.value, option.title])
))

function nodeLabel(nodeUuid: string): string {
  return nodeLabels.value.get(nodeUuid) || t('unifiedTimeline.nodeUnknown', '节点')
}

const rankOptions = computed(() => Array.from(new Set(
  events.value.map(event => event.rank).filter((value): value is number => value !== null)
)).sort((left, right) => left - right))

function buildParams(cursor?: string | null): Record<string, string | number | boolean | null | undefined> {
  const params: Record<string, string | number | boolean | null | undefined> = { limit: 50 }
  if (props.runId) params.run_id = props.runId
  if (props.jobId) params.job_id = props.jobId
  if (filterSource.value) params.source = filterSource.value
  if (filterStatus.value) params.status = filterStatus.value
  if (filterNodeUuid.value) params.node_uuid = filterNodeUuid.value
  if (filterRank.value !== null) params.rank = filterRank.value
  if (cursor) params.cursor = cursor
  return params
}

function refresh(): void {
  if (!loading.value && !loadingMore.value) void load()
}

async function load(): Promise<void> {
  const generation = ++readGeneration
  activeReadController?.abort()
  const controller = new AbortController()
  activeReadController = controller
  loading.value = true
  loadingMore.value = false
  loaded.value = false
  loadError.value = false
  events.value = []
  nextCursor.value = null
  total.value = 0
  try {
    const data = await apiCall(client => client.get<TimelineResponse>(
      trainingEndpoints.unifiedTimeline.list(props.projectId, buildParams()),
      { signal: controller.signal },
    ), { silent: true })
    if (generation !== readGeneration || controller.signal.aborted) return
    if (data) {
      events.value = data.events || []
      const mergedNodes = new Set([
        ...knownNodeUuids.value,
        ...events.value.map(event => event.node_uuid).filter(value => Boolean(value)),
      ])
      knownNodeUuids.value = Array.from(mergedNodes).sort()
      nextCursor.value = data.next_cursor || null
      total.value = data.total || 0
      loaded.value = true
    } else {
      loadError.value = true
    }
  } catch {
    if (generation === readGeneration && !controller.signal.aborted) loadError.value = true
  } finally {
    if (generation === readGeneration) {
      loading.value = false
      activeReadController = null
    }
  }
}

async function loadMore(): Promise<void> {
  if (!nextCursor.value || loadingMore.value || loading.value) return
  const generation = readGeneration
  const controller = new AbortController()
  activeReadController = controller
  loadingMore.value = true
  try {
    const data = await apiCall(client => client.get<TimelineResponse>(
      trainingEndpoints.unifiedTimeline.list(props.projectId, buildParams(nextCursor.value)),
      { signal: controller.signal },
    ), { silent: true })
    if (generation !== readGeneration || controller.signal.aborted) return
    if (data) {
      events.value = [...events.value, ...(data.events || [])]
      const mergedNodes = new Set([
        ...knownNodeUuids.value,
        ...events.value.map(event => event.node_uuid).filter(value => Boolean(value)),
      ])
      knownNodeUuids.value = Array.from(mergedNodes).sort()
      nextCursor.value = data.next_cursor || null
      total.value = data.total || total.value
      loadError.value = false
    } else {
      loadError.value = true
    }
  } catch {
    if (generation === readGeneration && !controller.signal.aborted) loadError.value = true
  } finally {
    if (generation === readGeneration) {
      loadingMore.value = false
      activeReadController = null
    }
  }
}

function statusColor(status: string): string {
  const map: Record<string, string> = {
    info: 'info',
    success: 'success',
    warning: 'warning',
    error: 'error',
    critical: 'error',
  }
  return map[status] || 'info'
}

function sourceColor(source: string): string {
  const map: Record<string, string> = {
    sdk: 'primary',
    tensorboard: 'secondary',
    runner: 'success',
    scheduler: 'warning',
    telemetry: 'info',
    checkpoint: 'accent',
  }
  return map[source] || 'primary'
}

function sourceLabel(source: string): string {
  const labels: Record<string, string> = {
    sdk: 'SDK',
    tensorboard: 'TensorBoard',
    runner: '运行环境',
    scheduler: '调度器',
    telemetry: '资源监控',
    checkpoint: 'Checkpoint',
  }
  return labels[source]
    ? t(`unifiedTimeline.sources.${source}`, labels[source])
    : t('unifiedTimeline.sourceUnknown', '系统事件')
}

function eventTypeLabel(eventType: string): string {
  const knownEventTypes: Record<string, { key: string; fallback: string }> = {
    'training.tracking.run.started': { key: 'runStarted', fallback: '训练记录已开始' },
    'training.tracking.run.ended': { key: 'runEnded', fallback: '训练记录已结束' },
    'training.tensorboard.event.parsed': { key: 'tensorboardEventParsed', fallback: 'TensorBoard 指标已解析' },
    'training.job.submitted': { key: 'jobSubmitted', fallback: '任务已提交' },
    'training.job.state_changed': { key: 'jobStateChanged', fallback: '任务状态更新' },
    'training.job.cancelled': { key: 'jobCancelled', fallback: '任务已取消' },
    'training.job.settled': { key: 'jobSettled', fallback: '资源用量核算完成' },
    'training.archive.completed': { key: 'archiveCompleted', fallback: '归档清理完成' },
    'training.archive.pending': { key: 'archivePending', fallback: '等待归档清理' },
    'training.observed.runner.cleanup.completed': { key: 'runnerCleanupCompleted', fallback: '运行环境清理完成' },
    'training.observed.runner.cleanup.failed': { key: 'runnerCleanupFailed', fallback: '运行环境清理失败' },
    'training.job.cleanup.replay.requested': { key: 'cleanupReplayRequested', fallback: '已请求重新清理环境' },
    'runner.exec.log_chunk': { key: 'logChunk', fallback: '日志采集记录' },
  }
  const entry = knownEventTypes[eventType]
  if (entry) {
    return t(`unifiedTimeline.eventTypes.${entry.key}`, entry.fallback)
  }
  if (eventType.startsWith('training.observed.scheduler.gpu.allocated')) {
    return t('unifiedTimeline.eventTypes.gpuAllocated', '已分配计算资源')
  }
  if (eventType.startsWith('training.observed.scheduler.job.dispatched')) {
    return t('unifiedTimeline.eventTypes.jobDispatched', '已派发至运行节点')
  }
  if (eventType.startsWith('training.observed.runner.exec.state_changed')) {
    return t('unifiedTimeline.eventTypes.runnerStateChanged', '运行环境状态更新')
  }
  return t('unifiedTimeline.eventTypeUnknown', '运行事件')
}

function displayEventLabel(event: TimelineEvent): string {
  const rawLabel = String(event.label || '').trim()
  if (!rawLabel || isRawEventIdentifier(rawLabel)) {
    return eventTypeLabel(event.event_type)
  }
  return rawLabel
}

function displayEventSummary(event: TimelineEvent): string {
  const rawSummary = String(event.summary || '').trim()
  if (!rawSummary || isRawEventIdentifier(rawSummary)) return ''
  if (rawSummary === displayEventLabel(event)) return ''
  return rawSummary
}

function displayEventActor(actor: string | null | undefined): string {
  const kind = classifyTimelineActor(actor)
  if (kind === 'none') return ''
  if (kind === 'user') return String(actor || '').trim()
  if (kind === 'scheduler') return t('training_core.jobDetail.timeline.actors.scheduler', '资源调度器')
  if (kind === 'runner') return t('training_core.jobDetail.timeline.actors.runner', '运行环境')
  if (kind === 'agent') return t('training_core.jobDetail.timeline.actors.agent', 'Agent')
  return t('training_core.jobDetail.timeline.actors.system', '系统服务')
}

function formatTime(value: string | null): string {
  if (!value) return ''
  try {
    const date = new Date(value)
    if (Number.isNaN(date.getTime())) return value
    return date.toLocaleString(undefined, {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
  } catch {
    return value
  }
}

watch([() => props.projectId, () => props.jobId, () => props.runId], () => {
  knownNodeUuids.value = []
})

watch([() => props.projectId, () => props.jobId, () => props.runId, filterSource, filterStatus, filterNodeUuid, filterRank], () => {
  load()
})

onBeforeUnmount(() => { readGeneration++; activeReadController?.abort() })

onMounted(() => {
  load()
})
</script>

<style scoped>
.unified-timeline-panel {
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18)) !important;
  border-radius: var(--sm-radius, 8px) !important;
  overflow: hidden;
}

.unified-timeline-panel__header {
  padding: 10px 16px;
  min-height: 48px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  font-size: 0.9375rem !important;
  font-weight: 600;
}

.unified-timeline-panel__header--divided {
  border-bottom: 1px solid rgba(var(--v-border-color), 0.14);
}

.unified-timeline-panel__header-icon {
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.unified-timeline-panel__body {
  padding: 14px 16px;
}

.unified-timeline-panel__filters {
  padding: 12px;
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 14%, rgb(var(--v-theme-surface)));
}

.unified-timeline-panel__filter-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 10px;
}

.unified-timeline-panel__time {
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-variant-numeric: tabular-nums;
}

.unified-timeline-panel__mobile-time {
  display: none;
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-variant-numeric: tabular-nums;
}

@media (max-width: 600px) {
  .unified-timeline-panel__timeline :deep(.v-timeline-item__opposite) {
    display: none;
  }

  .unified-timeline-panel__timeline.v-timeline--vertical.v-timeline {
    grid-template-columns: 0 min-content minmax(0, 1fr);
  }

  .unified-timeline-panel__timeline :deep(.v-timeline-item__body) {
    min-width: 0;
    padding-inline-start: 14px !important;
  }

  .unified-timeline-panel__mobile-time {
    display: block;
  }
}

.unified-timeline-panel__item {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  overflow-wrap: anywhere;
}

.unified-timeline-panel__item-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
}

.unified-timeline-panel__meta-chip {
  padding: 1px 6px;
  border-radius: 4px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 34%, transparent);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 0.72rem;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.unified-timeline-panel__empty {
  display: grid;
  justify-items: center;
  gap: 10px;
  padding: 28px 12px;
  color: rgba(var(--v-theme-on-surface), 0.58);
  text-align: center;
}

.unified-timeline-panel__empty-icon {
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 50%;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.56);
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
