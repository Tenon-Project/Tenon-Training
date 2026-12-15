<template>
  <article class="report-metric-chart" :aria-label="metric.name">
    <header class="report-metric-chart__header">
      <div>
        <h3 class="text-subtitle-2 mb-1">{{ metric.name }}</h3>
      </div>
      <div class="report-metric-chart__legend">
        <span v-for="(run, index) in visibleRuns" :key="run.id" class="report-metric-chart__legend-item">
          <i class="report-metric-chart__legend-dot" :style="{ backgroundColor: palette[index % palette.length] }" />
          {{ run.name }}
        </span>
      </div>
    </header>
    <PluginChart
      v-if="hasPoints"
      :option="option"
      height="164px"
    />
    <p v-else class="text-body-2 text-medium-emphasis mb-0">
      {{ t('training_core.reportWorkspace.noMetricPoints', '该指标暂无可绘制的数值样本') }}
    </p>
  </article>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { ReportMetricComparison, ReportMetricSeries, ReportRunSummary } from '../utils/experimentReport.ts'

const props = defineProps<{
  metric: ReportMetricComparison
  runs: ReportRunSummary[]
}>()

const { t } = useTrainingI18n()

/** 多 run 对比配色。 */
const palette = ['#1565c0', '#2e7d32', '#8e24aa', '#ef6c00', '#00838f', '#6d4c41']

/** run_id 到指标序列的映射。 */
const seriesByRun = computed(() => new Map(props.metric.per_run.map(series => [series.run_id, series])))

/** 有指标数据的 run 列表。 */
const visibleRuns = computed(() => props.runs.filter(run => seriesByRun.value.has(run.id)))

/** 有指标数据的具体序列。 */
const visibleSeries = computed(() => visibleRuns.value
  .map(run => seriesByRun.value.get(run.id))
  .filter((series): series is ReportMetricSeries => Boolean(series)))

/** 是否至少有一条序列含数据点。 */
const hasPoints = computed(() => visibleSeries.value.some(series => series.points.length > 0))

/**
 * 数值展示：量级越大保留越少小数，避免长数字挤占轴标签。
 *
 * @param value 原始数值。
 * @returns 展示文案。
 */
function formatValue(value: number): string {
  if (!Number.isFinite(value)) return '-'
  if (Math.abs(value) >= 100) return value.toFixed(0)
  if (Math.abs(value) >= 1) return value.toFixed(2)
  return value.toFixed(4)
}

/** 图表 option：以训练步为横轴的多 run 对比折线。 */
const option = computed(() => {
  const series = visibleSeries.value.map((item, index) => {
    const color = palette[index % palette.length]
    return {
      type: 'line',
      name: visibleRuns.value[index]?.name || item.run_id,
      smooth: true,
      showSymbol: false,
      lineStyle: { width: 3, color },
      itemStyle: { color },
      data: item.points.map(point => [point.step, Number(point.value)]),
    }
  })

  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 12, right: 48, bottom: 8, left: 4, containLabel: true },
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
      splitLine: { lineStyle: { color: 'rgba(128,128,128,0.16)' } },
    },
    series,
  }
})
</script>

<style scoped>
.report-metric-chart {
  min-width: 0;
  padding: 12px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .12));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.report-metric-chart__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 4px;
}

.report-metric-chart__legend {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px 12px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
}

.report-metric-chart__legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.report-metric-chart__legend-dot {
  width: 8px;
  height: 8px;
  flex: 0 0 auto;
  border-radius: 50%;
}

@media (max-width: 767px) {
  .report-metric-chart {
    padding: 12px;
  }

  .report-metric-chart__header {
    display: block;
  }

  .report-metric-chart__legend {
    justify-content: flex-start;
    margin-top: 8px;
  }
}
</style>
