<template>
  <div class="run-metric-panel">
    <div v-if="loading && !hasMetrics" class="run-metric-panel__state" role="status">
      <v-progress-linear indeterminate color="primary" class="run-metric-panel__progress" />
      <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>
    <v-alert v-else-if="loadError && !hasMetrics" type="error" variant="tonal" density="compact" role="alert">
      <span>{{ loadError }}</span>
      <template #append>
        <v-btn variant="text" size="small" @click="reload">
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </template>
    </v-alert>
    <div v-else-if="!hasMetrics" class="run-metric-panel__empty" data-test="run-metric-empty">
      <v-icon icon="mdi-chart-line-variant" size="34" class="run-metric-panel__empty-icon" />
      <div class="run-metric-panel__empty-title">{{ t('training_core.runMetrics.empty', '暂无指标数据') }}</div>
      <div class="run-metric-panel__empty-hint">
        {{ t('training_core.runMetrics.emptyHint', 'SDK 上报或框架解析的指标会显示在这里') }}
      </div>
    </div>
    <template v-else>
      <v-alert v-if="loadError" type="error" variant="tonal" density="compact" role="alert" class="mb-3">
        <span>{{ loadError }}</span>
        <template #append>
          <v-btn variant="text" size="small" @click="load">
            {{ t('training_core.common.actions.retry', '重试') }}
          </v-btn>
        </template>
      </v-alert>
      <div v-if="loading && chartItems.length === 0" class="run-metric-panel__state" role="status">
        <v-progress-linear indeterminate color="primary" class="run-metric-panel__progress" />
        <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
      </div>
      <MetricChartGrid
        v-else
        v-model:smooth="smooth"
        :charts="chartItems"
        :default-focus-name="defaultName"
        :empty-text="selectedRank !== null
          ? t('training_core.runMetrics.noMatch', '没有匹配当前筛选条件的指标')
          : t('training_core.runMetrics.empty', '暂无指标数据')"
        data-test="run-metric-grid"
      >
        <template #toolbar-filters>
          <v-select
            v-if="rankOptions.length > 1"
            v-model="selectedRank"
            class="run-metric-panel__rank-select"
            data-test="run-metric-rank"
            :items="rankOptions"
            item-title="title"
            item-value="value"
            :loading="loading"
            density="compact"
            variant="outlined"
            hide-details
            :label="t('training_core.runMetrics.rank', 'Rank')"
            @update:model-value="onRankChange"
          />
        </template>
        <template #toolbar-end>
          <v-btn
            variant="text"
            size="small"
            icon="mdi-refresh"
            :loading="loading"
            :aria-label="t('training_core.common.actions.refresh', '刷新')"
            data-test="run-metric-refresh"
            @click="refresh"
          />
        </template>
      </MetricChartGrid>
      <p v-if="atPointBudget" class="text-caption text-medium-emphasis mt-2 mb-0">
        {{ t('training_core.runMetrics.limitedSeriesHint', '指标点达到服务端返回上限，可能仅显示抽样后的原始记录。') }}
      </p>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { useJobTelemetryStream } from './composables/useJobTelemetryStream.ts'
import { sameUuid } from './utils/uuid.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import MetricChartGrid, { type MetricChartItem, type MetricCoverage } from './components/MetricChartGrid.vue'

interface MetricPoint { step: number; value: string; wall_time?: string | null }
interface MetricSeries { name: string; rank: number; source: string; points: MetricPoint[] }
interface MetricName { name: string; rank: number; source: string }
interface RankOption { title: string; value: number | null }

const props = defineProps<{ runId: string; jobId?: string; defaultName?: string; poll?: boolean }>()
const emit = defineEmits<{ 'metrics-loaded': [coverage: MetricCoverage] }>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const RUN_SERIES_POINT_BUDGET = 2000
const BASE_POLL_MS = 10000
const MAX_POLL_MS = 60000

const names = ref<MetricName[]>([])
const selectedRank = ref<number | null>(null)
const smooth = ref(false)
const loading = ref(false)
const loadError = ref('')
const series = ref<MetricSeries[]>([])
const hasLoadedSeries = ref(false)
let latestRequest = 0
let activeController: AbortController | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null
let consecutiveErrors = 0

const hasMetrics = computed(() => names.value.length > 0)
const atPointBudget = computed(() => series.value.some(item => item.points.length >= RUN_SERIES_POINT_BUDGET))
const streamJobId = computed(() => props.jobId || '')
const streamActive = computed(() => Boolean(props.poll && props.jobId))
const telemetryStream = useJobTelemetryStream(streamJobId, streamActive, ['run_metric', 'job_metric'], () => {
  void refresh()
})

function clearPollTimer(): void {
  if (pollTimer !== null) clearTimeout(pollTimer)
  pollTimer = null
}

function scheduleNextPoll(): void {
  clearPollTimer()
  if (!props.poll || !props.runId || telemetryStream.status.value === 'open') return
  if (typeof document !== 'undefined' && document.hidden) return
  const delay = Math.min(BASE_POLL_MS * (2 ** consecutiveErrors), MAX_POLL_MS)
  pollTimer = setTimeout(() => void refresh(), delay)
}

watch(telemetryStream.status, nextStatus => {
  if (nextStatus === 'open') clearPollTimer()
  else if (props.poll && props.runId && activeController === null && pollTimer === null) scheduleNextPoll()
})

function onVisibilityChange(): void {
  if (typeof document === 'undefined') return
  if (document.hidden) {
    clearPollTimer()
  } else if (props.poll && props.runId && !streamActive.value && activeController === null) {
    void refresh()
  }
}

function abortActive(): void {
  activeController?.abort()
  activeController = null
  clearPollTimer()
}

const rankOptions = computed<RankOption[]>(() => {
  const ranks = new Set<number>()
  names.value.forEach((item) => {
    ranks.add(item.rank)
  })
  const sorted = [...ranks].sort((a, b) => a - b)
  if (sorted.length <= 1) return []
  return [
    { title: t('training_core.runMetrics.allRanks', '全部'), value: null },
    ...sorted.map(rank => ({ title: String(rank), value: rank })),
  ]
})

async function loadNames(preserveRank = false): Promise<boolean> {
  if (!props.runId) {
    names.value = []
    series.value = []
    hasLoadedSeries.value = false
    return false
  }
  abortActive()
  const runId = props.runId
  const controller = new AbortController()
  activeController = controller
  const request = ++latestRequest
  const current = () => request === latestRequest && !controller.signal.aborted && sameUuid(props.runId, runId)
  loading.value = true
  loadError.value = ''
  try {
    const response = await apiCall<unknown>(
      c => c.get(trainingEndpoints.tracking.runMetricNames(runId), { signal: controller.signal }),
      { silent: true },
    )
    if (!current()) return false
    const parsed = parseMetricNamesResponse(response, runId)
    names.value = parsed
    if (!parsed.length) {
      series.value = []
      hasLoadedSeries.value = false
    }
    if (!preserveRank || (selectedRank.value !== null && !parsed.some(item => item.rank === selectedRank.value))) {
      selectedRank.value = null
    }
    return parsed.length > 0
  } catch (cause) {
    if (!current()) return false
    hasLoadedSeries.value = false
    if (!preserveRank || [401, 403, 404].includes(trainingApiErrorStatus(cause) ?? 0)) {
      names.value = []
      series.value = []
      hasLoadedSeries.value = false
    }
    consecutiveErrors = Math.min(consecutiveErrors + 1, 4)
    loadError.value = t('training_core.runMetrics.errors.loadFailed', '无法加载指标数据，请重试')
    return false
  } finally {
    if (request === latestRequest) {
      loading.value = false
      if (activeController === controller) activeController = null
    }
  }
}

async function load(): Promise<void> {
  if (!props.runId || !hasMetrics.value) {
    series.value = []
    scheduleNextPoll()
    return
  }
  abortActive()
  const runId = props.runId
  const controller = new AbortController()
  activeController = controller
  const request = ++latestRequest
  const current = () => request === latestRequest && !controller.signal.aborted && sameUuid(props.runId, runId)
  loading.value = true
  loadError.value = ''
  try {
    const params: Record<string, string | number> = {}
    const rank = selectedRank.value
    if (rank !== null && Number.isSafeInteger(rank) && rank >= 0) params.rank = rank
    const response = await apiCall<unknown>(
      c => c.get(trainingEndpoints.tracking.runMetrics(runId, params), { signal: controller.signal }),
      { silent: true },
    )
    if (!current()) return
    series.value = parseMetricsResponse(response, runId, rank)
    hasLoadedSeries.value = true
    consecutiveErrors = 0
  } catch (cause) {
    if (!current()) return
    hasLoadedSeries.value = false
    if ([401, 403, 404].includes(trainingApiErrorStatus(cause) ?? 0)) {
      names.value = []
      series.value = []
    }
    consecutiveErrors = Math.min(consecutiveErrors + 1, 4)
    loadError.value = t('training_core.runMetrics.errors.loadFailed', '无法加载指标数据，请重试')
  } finally {
    if (request === latestRequest) {
      loading.value = false
      if (activeController === controller) activeController = null
      scheduleNextPoll()
    }
  }
}

function onRankChange(): void {
  hasLoadedSeries.value = false
  series.value = []
  void load()
}

async function refresh(): Promise<void> {
  if (await loadNames(true)) {
    await load()
  } else {
    scheduleNextPoll()
  }
}

async function reload(): Promise<void> {
  abortActive()
  latestRequest++
  names.value = []
  series.value = []
  hasLoadedSeries.value = false
  selectedRank.value = null
  loadError.value = ''
  consecutiveErrors = 0
  if (!props.runId) {
    loading.value = false
    return
  }
  if (await loadNames(false)) {
    await load()
  } else {
    scheduleNextPoll()
  }
}

/** 图例与 tooltip 共用的序列显示名：附带 rank 和非 SDK 来源。 */
function seriesLabel(item: { name: string; rank: number; source: string }): string {
  const rankSuffix = item.rank ? `@${item.rank}` : ''
  const sourceSuffix = item.source !== 'sdk' ? ` · ${metricSourceLabel(item.source)}` : ''
  return `${item.name}${rankSuffix}${sourceSuffix}`
}

const chartItems = computed<MetricChartItem[]>(() => {
  const grouped = new Map<string, MetricSeries[]>()
  for (const item of series.value) {
    const bucket = grouped.get(item.name) ?? []
    bucket.push(item)
    grouped.set(item.name, bucket)
  }

  // 按 metric-names 的出现顺序优先排列，再补充其余序列
  const order = new Map<string, number>()
  names.value.forEach(item => {
    if (!order.has(item.name)) order.set(item.name, order.size)
  })

  return [...grouped.entries()]
    .sort(([a], [b]) => {
      const oa = order.get(a) ?? Number.MAX_SAFE_INTEGER
      const ob = order.get(b) ?? Number.MAX_SAFE_INTEGER
      return oa !== ob ? oa - ob : a.localeCompare(b)
    })
    .map(([name, groupSeries]) => {
      const sources = new Set(groupSeries.map(s => s.source))
      const onlySource = sources.size === 1 ? ([...sources][0] ?? '') : ''
      const badge = onlySource && onlySource !== 'sdk' ? metricSourceLabel(onlySource) : undefined

      return {
        name,
        badge,
        series: groupSeries.map(item => {
          const points = item.points
            .map(point => [point.step, Number(point.value)] as [number, number])
            .sort((a, b) => a[0] - b[0])
          const last = points[points.length - 1]
          return {
            key: `${item.name}:${item.rank}:${item.source}`,
            label: seriesLabel(item),
            points,
            lastValue: last ? last[1] : null,
            lastStep: last ? last[0] : null,
          }
        }),
      }
    })
})

function metricSourceLabel(source: string): string {
  const labels: Record<string, string> = {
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

watch([series, hasLoadedSeries, atPointBudget, loadError], ([items, ready, limited, error]) => {
  emit('metrics-loaded', {
    complete: ready && !limited && !error,
    entries: ready ? items.map(item => ({ name: item.name, source: item.source,
      points: item.points.map(point => [point.step, Number(point.value)] as [number, number]) })) : [],
  })
}, { immediate: true })

watch(() => props.poll, (polling, prev) => {
  if (polling) {
    if (prev === false && activeController === null) void refresh()
    else scheduleNextPoll()
  } else {
    clearPollTimer()
  }
})

watch(() => props.runId, reload)

onMounted(() => {
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange)
  void reload()
})
onBeforeUnmount(() => {
  if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
  abortActive()
})

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isMetricName(value: unknown): value is MetricName {
  if (!isRecord(value)) return false
  return typeof value.name === 'string' && Boolean(value.name.trim()) && typeof value.rank === 'number' && Number.isSafeInteger(value.rank) && value.rank >= 0 && typeof value.source === 'string' && Boolean(value.source.trim())
}

function isMetricPoint(value: unknown): value is MetricPoint {
  if (!isRecord(value)) return false
  return typeof value.step === 'number' && Number.isSafeInteger(value.step) && value.step >= 0 && typeof value.value === 'string'
    && /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(value.value) && Number.isFinite(Number(value.value))
}

function isMetricSeries(value: unknown): value is MetricSeries {
  if (!isRecord(value)) return false
  return (
    isMetricName(value) &&
    Array.isArray(value.points) &&
    value.points.every(isMetricPoint)
  )
}

function assertUniqueSeries(items: MetricName[]): void {
  const keys = new Set<string>()
  for (const item of items) {
    const key = JSON.stringify([item.name, item.rank, item.source])
    if (keys.has(key)) throw new Error('Duplicate training metric series')
    keys.add(key)
  }
}

function parseMetricNamesResponse(value: unknown, expectedRunId: string): MetricName[] {
  if (!isRecord(value) || typeof value.run_id !== 'string' || !sameUuid(value.run_id, expectedRunId) || !Array.isArray(value.names) || !value.names.every(isMetricName)) {
    throw new Error('Training metric names response unavailable')
  }
  assertUniqueSeries(value.names)
  return value.names
}

function parseMetricsResponse(value: unknown, expectedRunId: string, expectedRank: number | null): MetricSeries[] {
  if (!isRecord(value) || typeof value.run_id !== 'string' || !sameUuid(value.run_id, expectedRunId) || !Array.isArray(value.series) || !value.series.every(isMetricSeries)) {
    throw new Error('Training metrics response unavailable')
  }
  if (expectedRank !== null && value.series.some(item => item.rank !== expectedRank)) throw new Error('Training metric rank mismatch')
  assertUniqueSeries(value.series)
  return value.series
}
</script>

<style scoped>
.run-metric-panel {
  min-inline-size: 0;
}

.run-metric-panel__rank-select {
  flex: 0 0 120px;
  inline-size: 120px;
}

.run-metric-panel__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 32px 16px;
}

.run-metric-panel__progress {
  max-inline-size: 200px;
}

.run-metric-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-block-size: 180px;
  padding: 24px 16px;
  text-align: center;
}

.run-metric-panel__empty-icon {
  margin-block-end: 2px;
  color: rgba(var(--v-theme-on-surface), 0.32);
}

.run-metric-panel__empty-title {
  font-size: 0.875rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.run-metric-panel__empty-hint {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.62);
}
</style>
