<template>
  <div class="resource-line-chart">
    <div v-if="hasPoints" class="resource-line-chart__metrics">
      <div
        v-for="item in latestMetrics"
        :key="item.label"
        class="resource-line-chart__metric-pill"
      >
        <span class="resource-line-chart__metric-dot" :style="{ backgroundColor: item.color }" aria-hidden="true" />
        <span class="resource-line-chart__metric-label">{{ item.label }}</span>
        <strong class="resource-line-chart__metric-value">{{ item.latestText }}</strong>
      </div>
    </div>
    <PluginChart
      v-if="hasPoints"
      :option="option"
      height="188px"
    />
    <div v-else class="resource-line-chart__empty">{{ emptyText }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'

/** 单条折线序列：按时间戳排序的点，unit 决定图例单位。 */
export interface ResourceChartSeries {
  label: string
  points: Array<{ ts: number; value: number }>
  unit?: string
}

const props = withDefaults(
  defineProps<{
    series: ResourceChartSeries[]
    /** Y 轴上限；资源百分比固定 100，缺省时按数据自适应。 */
    yMax?: number | null
    ySuffix?: string
    emptyText?: string
  }>(),
  { yMax: null, ySuffix: '', emptyText: '' },
)

/** 序列配色，按索引循环取用。 */
const COLORS = [
  'rgb(var(--v-theme-primary))',
  'rgb(var(--v-theme-secondary))',
  'rgb(var(--v-theme-tertiary))',
  'rgb(var(--v-theme-info))',
]

/** 是否至少有一条序列含数据点。 */
const hasPoints = computed(() => props.series.some(item => item.points.length > 0))
const activeSeries = computed(() => props.series.filter(item => item.points.length > 0))

const latestMetrics = computed(() =>
  activeSeries.value.map((item, index) => {
    const unit = props.ySuffix || item.unit || ''
    const lastPoint = item.points[item.points.length - 1]
    const latestValue = lastPoint ? formatValue(Number(lastPoint.value)) : '-'
    return {
      label: item.label,
      color: COLORS[index % COLORS.length],
      latestText: latestValue === '-' ? '-' : `${latestValue}${unit}`,
    }
  }),
)

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/**
 * 数值展示保留一位小数，避免长尾浮点噪声。
 *
 * @param value 原始数值。
 * @returns 展示文案。
 */
function formatValue(value: number): string {
  if (!Number.isFinite(value)) return '-'
  return Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(1)
}

/**
 * 时间轴按本地时钟展示时分。
 *
 * @param timestamp 毫秒时间戳。
 * @returns 展示文案。
 */
function formatTimestamp(timestamp: number): string {
  if (!timestamp) return ''
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return ''
  const hours = String(date.getHours()).padStart(2, '0')
  const minutes = String(date.getMinutes()).padStart(2, '0')
  return `${date.getMonth() + 1}/${date.getDate()} ${hours}:${minutes}`
}

/** 图表 option：时间轴 + 面积折线，末点保留高亮以便读数。 */
const option = computed(() => {
  const active = activeSeries.value
  const series = active.map((item, index) => {
    const color = COLORS[index % COLORS.length]
    return {
      type: 'line',
      name: item.label,
      smooth: true,
      showSymbol: false,
      symbolSize: 5,
      sampling: 'lttb',
      lineStyle: { width: 2, color },
      itemStyle: { color },
      areaStyle: { opacity: 0.1 },
      data: item.points.map(point => [point.ts, Number(point.value)]),
    }
  })

  const unit = props.ySuffix || active[0]?.unit || ''

  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 10, right: 12, bottom: active.length > 1 ? 28 : 8, left: 4, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      axisPointer: {
        type: 'line',
        lineStyle: { color: 'rgba(128, 128, 128, 0.35)', type: 'dashed' },
      },
      formatter: (params: Array<{ axisValueLabel?: string; seriesName?: string; value?: [number, number] }>) => {
        const items = Array.isArray(params) ? params : [params]
        if (items.length === 0) return ''
        const rawTs = Number(items[0]?.value?.[0] ?? 0)
        const header = escapeHtml(formatTimestamp(rawTs) || items[0]?.axisValueLabel || '')
        const rows = items.map(item => {
          const numeric = Number(item?.value?.[1] ?? 0)
          const label = escapeHtml(item?.seriesName ?? '')
          return `${label}: <strong>${formatValue(numeric)}${escapeHtml(unit)}</strong>`
        })
        return [header, ...rows].join('<br/>')
      },
    },
    legend: {
      show: active.length > 1,
      bottom: 0,
      type: 'scroll',
      itemWidth: 10,
      itemHeight: 8,
      textStyle: { fontSize: 11 },
    },
    xAxis: {
      type: 'time',
      axisLabel: {
        fontSize: 10,
        hideOverlap: true,
        formatter: (value: number) => formatTimestamp(value),
      },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value',
      min: 0,
      max: props.yMax ?? undefined,
      axisLabel: {
        fontSize: 10,
        formatter: (value: number) => `${formatValue(value)}${unit}`,
      },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: 'rgba(128, 128, 128, 0.14)', type: 'dashed' } },
    },
    series,
  }
})
</script>

<style scoped>
.resource-line-chart {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.resource-line-chart__metrics {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
}

.resource-line-chart__metric-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: 6px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
  font-size: 0.75rem;
}

.resource-line-chart__metric-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.resource-line-chart__metric-label {
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.resource-line-chart__metric-value {
  color: rgb(var(--v-theme-on-surface));
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}

.resource-line-chart__empty {
  padding: 20px 12px;
  border: 1px dashed rgba(var(--v-border-color), 0.22);
  border-radius: var(--sm-radius, 8px);
  text-align: center;
  font-size: 0.8125rem;
  color: rgba(var(--v-theme-on-surface), 0.56);
}
</style>
