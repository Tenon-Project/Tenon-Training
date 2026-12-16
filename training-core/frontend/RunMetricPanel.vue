<template>
  <div class="run-metric-panel">
    <div v-if="hasMetrics" class="run-metric-panel__toolbar">
      <v-select
        v-model="selectedName"
        class="run-metric-panel__metric-select"
        data-test="run-metric-select"
        :items="nameOptions"
        item-title="label"
        item-value="value"
        density="compact"
        variant="outlined"
        hide-details
        :label="t('training_core.runMetrics.metric', '指标')"
        @update:model-value="onMetricChange"
      />
      <v-select
        v-if="rankOptions.length > 1"
        v-model="selectedRank"
        class="run-metric-panel__rank-select"
        data-test="run-metric-rank"
        :items="rankOptions"
        item-title="title"
        item-value="value"
        density="compact"
        variant="outlined"
        hide-details
        :label="t('training_core.runMetrics.rank', 'Rank')"
        @update:model-value="load"
      />
      <v-switch
        v-model="smooth"
        class="run-metric-panel__smooth"
        density="compact"
        hide-details
        inset
        color="primary"
        :label="t('training_core.runMetrics.smooth', '平滑')"
      />
    </div>

    <div v-if="loading" class="run-metric-panel__state" role="status">
      <v-progress-linear indeterminate color="primary" class="run-metric-panel__progress" />
      <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>
    <v-alert v-else-if="loadError" type="error" variant="tonal" density="compact" role="alert">
      <span>{{ loadError }}</span>
      <template #append>
        <v-btn variant="text" size="small" @click="reload">
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </template>
    </v-alert>
    <div v-else-if="series.length === 0" class="run-metric-panel__empty" data-test="run-metric-empty">
      <v-icon icon="mdi-chart-line-variant" size="34" class="run-metric-panel__empty-icon" />
      <div class="run-metric-panel__empty-title">{{ t('training_core.runMetrics.empty', '暂无指标数据') }}</div>
      <div class="run-metric-panel__empty-hint">
        {{ t('training_core.runMetrics.emptyHint', 'SDK 上报或框架解析的指标会显示在这里') }}
      </div>
    </div>
    <template v-else>
      <PluginChart
        :option="option"
        height="220px"
      />
      <div class="run-metric-panel__legend">
        <span v-for="(s, idx) in series" :key="`s${idx}`" class="run-metric-panel__legend-item">
          <v-icon :color="colors[idx % colors.length]" size="8" icon="mdi-circle" />
          <span class="run-metric-panel__legend-name">{{ seriesLabel(s) }}</span>
          <strong class="run-metric-panel__legend-value">{{ lastValue(s) }}</strong>
        </span>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'

interface MetricPoint { step: number; value: string; wall_time?: string | null }
interface MetricSeries { name: string; rank: number; source: string; points: MetricPoint[] }
interface MetricName { name: string; rank: number; source: string }
interface MetricNameOption { label: string; value: string }
interface RankOption { title: string; value: number | null }

const props = defineProps<{ runId: string; defaultName?: string }>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const colors = ['#1976d2', '#e53935', '#43a047', '#fb8c00', '#8e24aa', '#00897b']
const names = ref<MetricName[]>([])
const selectedName = ref('')
const selectedRank = ref<number | null>(null)
const smooth = ref(false)
const loading = ref(false)
const loadError = ref('')
const series = ref<MetricSeries[]>([])
let latestRequest = 0

const hasMetrics = computed(() => names.value.length > 0)

const nameOptions = computed<MetricNameOption[]>(() => {
  const sourcesByName = new Map<string, Set<string>>()
  names.value.forEach((item) => {
    const sources = sourcesByName.get(item.name) ?? new Set<string>()
    sources.add(item.source)
    sourcesByName.set(item.name, sources)
  })
  const seen = new Set<string>()
  const options: MetricNameOption[] = []
  names.value.forEach((item) => {
    if (seen.has(item.name)) return
    seen.add(item.name)
    const sources = sourcesByName.get(item.name) ?? new Set<string>()
    const onlySource = sources.size === 1 ? ([...sources][0] ?? '') : ''
    const suffix = onlySource && onlySource !== 'sdk' ? ` · ${metricSourceLabel(onlySource)}` : ''
    options.push({ label: `${item.name}${suffix}`, value: item.name })
  })
  return options
})

const rankOptions = computed<RankOption[]>(() => {
  const ranks = new Set<number>()
  names.value.forEach((item) => {
    if (item.name === selectedName.value) ranks.add(item.rank)
  })
  const sorted = [...ranks].sort((a, b) => a - b)
  if (sorted.length <= 1) return []
  return [
    { title: t('training_core.runMetrics.allRanks', '全部'), value: null },
    ...sorted.map(rank => ({ title: String(rank), value: rank })),
  ]
})

async function loadNames(): Promise<boolean> {
  const request = ++latestRequest
  loading.value = true
  loadError.value = ''
  try {
    const response = await apiCall<unknown>(c => c.get(trainingEndpoints.tracking.runMetricNames(props.runId)), { silent: true })
    if (request !== latestRequest) return false
    const parsed = parseMetricNamesResponse(response)
    names.value = parsed
    if (props.defaultName && parsed.some(item => item.name === props.defaultName)) {
      selectedName.value = props.defaultName
    } else if (!parsed.some(item => item.name === selectedName.value)) {
      selectedName.value = parsed[0]?.name ?? ''
    }
    selectedRank.value = null
    return true
  } catch {
    if (request !== latestRequest) return false
    names.value = []
    series.value = []
    loadError.value = t('training_core.runMetrics.errors.loadFailed', '无法加载指标数据，请重试')
    return false
  } finally {
    if (request === latestRequest) loading.value = false
  }
}

async function load(): Promise<void> {
  const name = selectedName.value
  if (!name) {
    series.value = []
    return
  }
  const request = ++latestRequest
  loading.value = true
  loadError.value = ''
  try {
    const params: Record<string, string | number> = { name }
    if (selectedRank.value !== null && !Number.isNaN(selectedRank.value)) params.rank = selectedRank.value
    const response = await apiCall<unknown>(
      c => c.get(trainingEndpoints.tracking.runMetrics(props.runId, params)),
      { silent: true },
    )
    if (request !== latestRequest) return
    series.value = parseMetricsResponse(response)
  } catch {
    if (request !== latestRequest) return
    series.value = []
    loadError.value = t('training_core.runMetrics.errors.loadFailed', '无法加载指标数据，请重试')
  } finally {
    if (request === latestRequest) loading.value = false
  }
}

function onMetricChange(): void {
  selectedRank.value = null
  void load()
}

async function reload(): Promise<void> {
  names.value = []
  series.value = []
  selectedName.value = ''
  selectedRank.value = null
  if (await loadNames()) await load()
}

/** 图例与 tooltip 共用的序列显示名：附带 rank 和非 SDK 来源。 */
function seriesLabel(item: { name: string; rank: number; source: string }): string {
  const rankSuffix = item.rank ? `@${item.rank}` : ''
  const sourceSuffix = item.source !== 'sdk' ? ` · ${metricSourceLabel(item.source)}` : ''
  return `${item.name}${rankSuffix}${sourceSuffix}`
}

/** 图表 option：以训练步为横轴的多序列指标折线。 */
const option = computed(() => {
  const rows = series.value.map((item, index) => ({
    type: 'line',
    name: seriesLabel(item),
    smooth: smooth.value,
    showSymbol: false,
    sampling: 'lttb',
    lineStyle: { width: 2, color: colors[index % colors.length] },
    itemStyle: { color: colors[index % colors.length] },
    data: item.points
      .map(point => {
        const numeric = Number(point.value)
        return Number.isFinite(numeric) ? [Number(point.step), numeric] : null
      })
      .filter((point): point is [number, number] => point !== null),
  }))

  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 16, right: 40, bottom: 16, left: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      formatter: (params: Array<{ axisValueLabel?: string; seriesName?: string; value?: [number, number] }>) => {
        const items = Array.isArray(params) ? params : [params]
        if (items.length === 0) return ''
        const header = items[0]?.axisValueLabel ?? ''
        const body = items.map(item => `${item?.seriesName ?? ''}: ${Number(item?.value?.[1] ?? 0).toFixed(4)}`)
        return [header, ...body].join('<br/>')
      },
    },
    legend: { show: false },
    xAxis: {
      type: 'value',
      name: 'step',
      nameTextStyle: { fontSize: 10 },
      axisLabel: { fontSize: 11 },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value',
      scale: true,
      axisLabel: { fontSize: 11 },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: 'rgba(128,128,128,0.15)' } },
    },
    series: rows,
  }
})

function lastValue(s: MetricSeries): string {
  const last = s.points[s.points.length - 1]
  if (!last) return '-'
  const v = Number(last.value)
  return Number.isNaN(v) ? String(last.value) : v.toFixed(4)
}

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

watch(() => props.runId, reload)

onMounted(reload)

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isMetricName(value: unknown): value is MetricName {
  if (!isRecord(value)) return false
  return typeof value.name === 'string' && typeof value.rank === 'number' && typeof value.source === 'string'
}

function isMetricPoint(value: unknown): value is MetricPoint {
  if (!isRecord(value)) return false
  return typeof value.step === 'number' && typeof value.value === 'string'
}

function isMetricSeries(value: unknown): value is MetricSeries {
  if (!isRecord(value)) return false
  return (
    typeof value.name === 'string' &&
    typeof value.rank === 'number' &&
    typeof value.source === 'string' &&
    Array.isArray(value.points) &&
    value.points.every(isMetricPoint)
  )
}

function parseMetricNamesResponse(value: unknown): MetricName[] {
  if (!isRecord(value) || typeof value.run_id !== 'string' || !Array.isArray(value.names) || !value.names.every(isMetricName)) {
    throw new Error('Training metric names response unavailable')
  }
  return value.names
}

function parseMetricsResponse(value: unknown): MetricSeries[] {
  if (!isRecord(value) || typeof value.run_id !== 'string' || !Array.isArray(value.series) || !value.series.every(isMetricSeries)) {
    throw new Error('Training metrics response unavailable')
  }
  return value.series
}
</script>

<style scoped>
.run-metric-panel {
  min-width: 0;
}

.run-metric-panel__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-bottom: 12px;
}

.run-metric-panel__metric-select {
  flex: 1 1 200px;
  min-width: 160px;
  max-width: 280px;
}

.run-metric-panel__rank-select {
  flex: 0 0 120px;
  width: 120px;
}

.run-metric-panel__smooth {
  flex: 0 0 auto;
}

.run-metric-panel__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 32px 16px;
}

.run-metric-panel__progress {
  max-width: 200px;
}

.run-metric-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 180px;
  padding: 24px 16px;
  text-align: center;
}

.run-metric-panel__empty-icon {
  margin-bottom: 2px;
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

.run-metric-panel__legend {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  margin-top: 8px;
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.run-metric-panel__legend-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}

.run-metric-panel__legend-name {
  overflow-wrap: anywhere;
}

.run-metric-panel__legend-value {
  color: rgb(var(--v-theme-on-surface));
  font-variant-numeric: tabular-nums;
}
</style>
