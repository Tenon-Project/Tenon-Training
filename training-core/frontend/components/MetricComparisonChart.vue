<template>
  <div class="training-metric-comparison">
    <header class="training-metric-comparison__header">
      <div>
        <div class="text-subtitle-2">{{ metricName }}</div>
        <div class="text-caption text-medium-emphasis">{{ rangeLabel }}</div>
      </div>
      <div class="training-metric-comparison__legend">
        <span v-for="item in renderedSeries" :key="item.jobId" class="training-metric-comparison__legend-item">
          <i :style="{ backgroundColor: item.color }" />{{ item.label }}
        </span>
      </div>
    </header>
    <PluginChart v-if="hasPoints" :option="option" height="220px" />
    <p v-else class="text-body-2 text-medium-emphasis mb-0 training-metric-comparison__empty">
      {{ t('training_core.experimentDetail.analysis.noMetricPoints', '该指标暂无可绘制的数值样本') }}
    </p>
    <div class="training-metric-comparison__latest">
      <div v-for="item in renderedSeries" :key="item.jobId" class="training-metric-comparison__latest-item">
        <span>{{ item.label }}</span>
        <strong>{{ item.latestValue }}</strong>
        <small>{{ pointCountLabel(item.rawPoints) }}</small>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

/** 单个指标采样点。 */
interface MetricPoint {
  step?: number
  value: string | number
}

/** 参与对比的任务指标序列。 */
export interface ComparisonMetricSeries {
  job_id: string
  points?: MetricPoint[]
  raw_points: number
}

/** 渲染所需的序列元数据。 */
interface RenderedSeries {
  jobId: string
  label: string
  color: string
  latestValue: string
  rawPoints: number
}

const props = defineProps<{
  metricName: string
  series: ComparisonMetricSeries[]
  jobLabels: Record<string, string>
}>()

const { t } = useTrainingI18n()

/** 多任务对比配色。 */
const colors = ['#1976D2', '#00897B', '#F9A825', '#D81B60', '#6D4C41', '#5E35B1', '#039BE5', '#7CB342']

/** 全部数值点，用于计算取值范围。 */
const numericValues = computed(() => props.series.flatMap(item => (
  (item.points || []).map(point => Number(point.value)).filter(Number.isFinite)
)))

/** 最小值。 */
const minimum = computed(() => numericValues.value.length ? Math.min(...numericValues.value) : 0)

/** 最大值。 */
const maximum = computed(() => numericValues.value.length ? Math.max(...numericValues.value) : 0)

/** 是否至少有一条序列含可绘制数值。 */
const hasPoints = computed(() => props.series.some(item => (
  (item.points || []).some(point => Number.isFinite(Number(point.value)))
)))

/** 序列元数据：标签、配色、末值与采样点数。 */
const renderedSeries = computed<RenderedSeries[]>(() => props.series.map((item, index) => {
  const validPoints = (item.points || []).filter(point => Number.isFinite(Number(point.value)))
  const latest = validPoints.at(-1)
  return {
    jobId: item.job_id,
    label: props.jobLabels[item.job_id] || t('training_core.experimentDetail.jobs.fallbackName', '未命名训练任务'),
    color: colors[index % colors.length],
    latestValue: latest ? formatValue(latest.value) : '—',
    rawPoints: item.raw_points,
  }
}))

/** 取值范围说明。 */
const rangeLabel = computed(() => t(
  'training_core.experimentDetail.analysis.metricRange',
  '范围 {min} - {max}',
  { min: formatValue(minimum.value), max: formatValue(maximum.value) },
))

/** 图表 option：以训练步为横轴的多任务指标对比。 */
const option = computed(() => {
  const series = props.series.map((item, index) => ({
    type: 'line',
    name: renderedSeries.value[index]?.label || item.job_id,
    smooth: true,
    showSymbol: false,
    lineStyle: { width: 2.5, color: colors[index % colors.length] },
    itemStyle: { color: colors[index % colors.length] },
    data: (item.points || [])
      .map((point, pointIndex) => {
        const step = Number.isFinite(Number(point.step)) ? Number(point.step) : pointIndex
        const numeric = Number(point.value)
        return Number.isFinite(numeric) ? [step, numeric] : null
      })
      .filter((point): point is [number, number] => point !== null),
  }))

  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 12, right: 16, bottom: 8, left: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      formatter: (params: Array<{ axisValueLabel?: string; seriesName?: string; value?: [number, number] }>) => {
        const items = Array.isArray(params) ? params : [params]
        if (items.length === 0) return ''
        const header = items[0]?.axisValueLabel ?? ''
        const rows = items.map(item => `${item?.seriesName ?? ''}: ${formatValue(Number(item?.value?.[1] ?? 0))}`)
        return [header, ...rows].join('<br/>')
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
      axisLabel: { fontSize: 11, formatter: (value: number) => formatValue(value) },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: 'rgba(128,128,128,0.18)' } },
    },
    series,
  }
})

/**
 * 数值展示：极端量级用科学计数法，常规值去掉多余的零。
 *
 * @param value 原始数值。
 * @returns 展示文案。
 */
function formatValue(value: string | number): string {
  const number = Number(value)
  if (!Number.isFinite(number)) return String(value)
  if (Math.abs(number) >= 1000 || (Math.abs(number) > 0 && Math.abs(number) < 0.001)) return number.toExponential(3)
  return number.toFixed(4).replace(/0+$/, '').replace(/\.$/, '')
}

/**
 * 采样点数文案。
 *
 * @param count 采样点数。
 * @returns 展示文案。
 */
function pointCountLabel(count: number): string {
  return t('training_core.experimentDetail.analysis.pointCount', '{count} 个采样点', { count })
}
</script>

<style scoped>
.training-metric-comparison {
  container-type: inline-size;
  border: 1px solid rgba(var(--v-border-color), 0.22);
  border-radius: 6px;
  padding: 12px;
}

.training-metric-comparison__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.training-metric-comparison__legend {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px 12px;
  font-size: 12px;
}

.training-metric-comparison__legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.training-metric-comparison__legend-item i {
  width: 10px;
  height: 3px;
}

.training-metric-comparison__empty {
  padding: 24px 0;
  text-align: center;
}

.training-metric-comparison__latest {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 8px;
  margin-top: 8px;
}

.training-metric-comparison__latest-item {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 2px 8px;
  font-size: 12px;
}

.training-metric-comparison__latest-item small {
  grid-column: 1 / -1;
  color: rgba(var(--v-theme-on-surface), 0.58);
}

@media (max-width: 600px) {
  .training-metric-comparison__header {
    flex-direction: column;
  }

  .training-metric-comparison__legend {
    justify-content: flex-start;
  }
}

@container (max-width: 520px) {
  .training-metric-comparison__header {
    flex-direction: column;
  }

  .training-metric-comparison__legend {
    justify-content: flex-start;
  }

  .training-metric-comparison__latest {
    grid-template-columns: 1fr;
  }
}
</style>
