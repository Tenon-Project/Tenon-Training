<template>
  <article class="resource-line-chart" :aria-label="title || undefined">
    <header v-if="title || hasPoints" class="resource-line-chart__header">
      <div v-if="title" class="resource-line-chart__title">{{ title }}</div>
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
    </header>
    <PluginChart
      v-if="hasPoints"
      :option="option"
      :height="height"
    />
    <div v-else class="resource-line-chart__empty">{{ emptyText }}</div>
    <slot name="footer" />
  </article>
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
    /** 卡片标题。 */
    title?: string
    /** Y 轴上限；资源百分比固定 100，缺省时按数据自适应。 */
    yMax?: number | null
    ySuffix?: string
    emptyText?: string
    startTs?: number
    endTs?: number
    height?: string
  }>(),
  { title: '', yMax: null, ySuffix: '', emptyText: '', height: '196px' },
)

/** Canvas 2D / ECharts 可直接解析的鲜明配色（避免 CSS var() 在 Canvas 退化为灰色）。 */
const COLORS = [
  '#1976d2',
  '#00897b',
  '#fb8c00',
  '#8e24aa',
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
 * 数值展示保留一位小数（大数值取整），避免长尾浮点噪声。
 *
 * @param value 原始数值。
 * @returns 展示文案。
 */
function formatValue(value: number): string {
  if (!Number.isFinite(value)) return '-'
  return Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(1)
}

/**
 * Y 轴刻度格式化：小数值自动保留两位有效小数，避免出现重复的 0.3 / 0.2 刻度。
 */
function formatAxisValue(value: number): string {
  if (!Number.isFinite(value)) return ''
  if (value === 0) return '0'
  const abs = Math.abs(value)
  if (abs >= 100) return value.toFixed(0)
  if (abs >= 1) return Number(value.toFixed(1)).toString()
  return Number(value.toFixed(2)).toString()
}

const axisWindow = computed(() => {
  const times = activeSeries.value
    .flatMap(item => item.points.map(point => point.ts))
    .filter(Number.isFinite)
  const dataStart = times.length ? times.reduce((a, b) => Math.min(a, b)) : 0
  const dataEnd = times.length ? times.reduce((a, b) => Math.max(a, b)) : 0
  const validWindow = typeof props.startTs === 'number' && typeof props.endTs === 'number' &&
    props.startTs > 0 && props.endTs > props.startTs
  const axisStart = validWindow ? props.startTs : dataStart === dataEnd ? dataStart - 15_000 : dataStart
  const axisEnd = validWindow ? props.endTs : dataStart === dataEnd ? dataEnd + 15_000 : dataEnd
  return { axisStart, axisEnd }
})

/**
 * 时间轴按本地时钟展示；跨度不超过 1 小时或强制模式（如 Tooltip）附带秒数。
 *
 * @param timestamp 毫秒时间戳。
 * @param forceSeconds 是否强制展示秒数。
 * @returns 展示文案。
 */
function formatTimestamp(timestamp: number, forceSeconds = false): string {
  if (!timestamp) return ''
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return ''
  const hours = String(date.getHours()).padStart(2, '0')
  const minutes = String(date.getMinutes()).padStart(2, '0')
  const seconds = String(date.getSeconds()).padStart(2, '0')
  const span = axisWindow.value.axisEnd - axisWindow.value.axisStart
  const showSeconds = forceSeconds || (span > 0 && span <= 60 * 60_000)
  return `${date.getMonth() + 1}/${date.getDate()} ${hours}:${minutes}${showSeconds ? ':' + seconds : ''}`
}

/** 图表 option：时间轴 + 渐变面积折线，顶部胶囊充当图例避免重复。 */
const option = computed(() => {
  const active = activeSeries.value
  const series = active.map((item, index) => {
    const color = COLORS[index % COLORS.length]
    return {
      type: 'line',
      name: item.label,
      smooth: false,
      showSymbol: item.points.length <= 12,
      symbolSize: 5,
      sampling: 'lttb',
      lineStyle: { width: 2, color },
      itemStyle: { color },
      areaStyle: {
        color: {
          type: 'linear',
          x: 0,
          y: 0,
          x2: 0,
          y2: 1,
          colorStops: [
            { offset: 0, color: `${color}26` },
            { offset: 1, color: `${color}03` },
          ],
        },
      },
      data: item.points.map(point => [point.ts, Number(point.value)]),
    }
  })

  const unit = props.ySuffix || active[0]?.unit || ''
  const { axisStart, axisEnd } = axisWindow.value

  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 12, right: 16, bottom: 12, left: 6, containLabel: true },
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
        const header = escapeHtml(formatTimestamp(rawTs, true) || items[0]?.axisValueLabel || '')
        const rows = items.map(item => {
          const numeric = Number(item?.value?.[1] ?? 0)
          const label = escapeHtml(item?.seriesName ?? '')
          return `${label}: <strong>${formatValue(numeric)}${escapeHtml(unit)}</strong>`
        })
        return [header, ...rows].join('<br/>')
      },
    },
    legend: { show: false },
    xAxis: {
      type: 'time',
      min: axisStart,
      max: axisEnd,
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
      interval: props.yMax === 100 ? 25 : undefined,
      splitNumber: 4,
      axisLabel: {
        fontSize: 10,
        formatter: (value: number) => `${formatAxisValue(value)}${unit}`,
      },
      axisLine: { show: false },
      axisTick: { show: false },
    },
    series,
  }
})
</script>

<style scoped>
.resource-line-chart {
  min-inline-size: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 14px 10px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
}

.resource-line-chart:hover {
  border-color: rgba(var(--v-theme-primary), 0.28);
}

.resource-line-chart__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 10px;
}

.resource-line-chart__title {
  font-size: 0.8125rem;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.resource-line-chart__metrics {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
}

.resource-line-chart__metric-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: 999px;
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
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.resource-line-chart__metric-value {
  color: rgb(var(--v-theme-on-surface));
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}

.resource-line-chart__empty {
  min-block-size: 140px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px 12px;
  border: 1px dashed rgba(var(--v-border-color), 0.2);
  border-radius: 8px;
  text-align: center;
  font-size: 0.8125rem;
  color: rgba(var(--v-theme-on-surface), 0.56);
}
</style>
