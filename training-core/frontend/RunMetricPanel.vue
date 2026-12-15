<template>
  <div class="run-metric-panel">
    <div class="d-flex flex-wrap align-center ga-2 mb-2">
      <v-select
        v-model="selectedName"
        :items="nameOptions"
        item-title="label"
        item-value="value"
        density="compact"
        variant="outlined"
        hide-details
        :label="t('training_core.runMetrics.metric', '指标')"
        style="max-width: 240px"
        @update:model-value="load"
      />
      <v-select
        v-model="selectedRank"
        :items="rankOptions"
        density="compact"
        variant="outlined"
        hide-details
        :label="t('training_core.runMetrics.rank', 'Rank')"
        style="max-width: 120px"
        @update:model-value="load"
      />
      <v-switch
        v-model="smooth"
        density="compact"
        hide-details
        color="primary"
        :label="t('training_core.runMetrics.smooth', '平滑')"
      />
      <v-spacer />
    </div>
    <div v-if="loading" class="text-center text-medium-emphasis py-6">
      {{ t('training_core.common.loading', '加载中...') }}
    </div>
    <v-alert v-else-if="loadError" type="error" variant="tonal" density="compact" class="mb-3">
      <span>{{ loadError }}</span>
      <template #append>
        <v-btn variant="text" size="small" @click="reload">
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </template>
    </v-alert>
    <div v-else-if="series.length === 0" class="text-center text-medium-emphasis py-6">
      {{ t('training_core.runMetrics.empty', '暂无指标数据') }}
    </div>
    <PluginChart
      v-else
      :option="option"
      height="220px"
    />
    <div v-if="series.length" class="d-flex flex-wrap ga-3 mt-1 text-caption text-medium-emphasis">
      <span v-for="(s, idx) in series" :key="`s${idx}`">
        <v-icon :color="colors[idx % colors.length]" size="8" icon="mdi-circle" />
        {{ s.name }}{{ s.rank ? `@${s.rank}` : '' }}{{ s.source !== 'sdk' ? ` · ${metricSourceLabel(s.source)}` : '' }}
        <strong>{{ lastValue(s) }}</strong>
      </span>
    </div>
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

const nameOptions = computed(() => {
  const set = new Map<string, MetricName & { label: string; value: string }>()
  names.value.forEach((n, index) => {
    const value = String(index)
    if (!set.has(value)) {
      set.set(value, {
        ...n,
        label: n.source && n.source !== 'sdk' ? `${n.name} · ${n.source}` : n.name,
        value,
      })
    }
  })
  return Array.from(set.values())
})

const rankOptions = computed(() => {
  const ranks = new Set<number>(names.value.map(n => n.rank))
  const list = [...ranks].sort((a, b) => a - b)
  return [
    { title: t('training_core.runMetrics.allRanks', '全部'), value: null as number | null },
    ...list.map(r => ({ title: String(r), value: r })),
  ]
})

async function loadNames(): Promise<boolean> {
  loading.value = true
  loadError.value = ''
  try {
    const response = await apiCall<unknown>(c => c.get(trainingEndpoints.tracking.runMetricNames(props.runId)), { silent: true })
    names.value = parseMetricNamesResponse(response)
    if (names.value.length && !selectedName.value) {
      const first = names.value[0]
      selectedName.value = nameOptions.value.find(option => option.name === first.name && option.rank === first.rank && option.source === first.source)?.value || ''
    }
    if (props.defaultName) {
      const preferredIndex = names.value.findIndex(n => n.name === props.defaultName)
      if (preferredIndex >= 0) selectedName.value = String(preferredIndex)
    }
    return true
  } catch {
    names.value = []
    series.value = []
    loadError.value = t('training_core.runMetrics.errors.loadFailed', '无法加载指标数据，请重试')
    return false
  } finally {
    loading.value = false
  }
}

async function load() {
  if (!selectedName.value) {
    series.value = []
    return
  }
  const selected = nameOptions.value.find(option => option.value === selectedName.value)
  if (!selected) {
    series.value = []
    return
  }
  loading.value = true
  loadError.value = ''
  try {
    const params: Record<string, string | number | null | undefined> = { name: selected.name }
    if (selected.rank !== null && !Number.isNaN(selected.rank)) params.rank = selected.rank
    if (selected.source) params.source = selected.source
    const response = await apiCall<unknown>(
      c => c.get(trainingEndpoints.tracking.runMetrics(props.runId, params as Record<string, string | number | boolean | null | undefined>)),
      { silent: true },
    )
    series.value = parseMetricsResponse(response)
  } catch {
    series.value = []
    loadError.value = t('training_core.runMetrics.errors.loadFailed', '无法加载指标数据，请重试')
  } finally {
    loading.value = false
  }
}

async function reload() {
  selectedName.value = ''
  if (await loadNames()) await load()
}

/** 图表 option：以训练步为横轴的多序列指标折线。 */
const option = computed(() => {
  const rows = series.value.map((item, index) => ({
    type: 'line',
    name: `${item.name}${item.rank ? `@${item.rank}` : ''}`,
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
    grid: { top: 12, right: 48, bottom: 8, left: 8, containLabel: true },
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
.run-metric-panel__chart {
  width: 100%;
  height: 220px;
  display: block;
}
</style>
