<template>
  <div class="metric-chart-grid">
    <div v-if="showToolbar" class="metric-chart-grid__toolbar">
      <slot name="toolbar-start" />
      <v-text-field
        v-if="charts.length > 1"
        v-model="searchQuery"
        class="metric-chart-grid__search"
        data-test="metric-search"
        density="compact"
        variant="outlined"
        hide-details
        clearable
        prepend-inner-icon="mdi-magnify"
        :placeholder="t('training_core.runMetrics.searchPlaceholder', '筛选指标名称...')"
        :aria-label="t('training_core.runMetrics.searchPlaceholder', '筛选指标名称...')"
      />
      <slot name="toolbar-filters" />
      <v-switch
        v-if="charts.length > 0"
        v-model="smoothModel"
        class="metric-chart-grid__smooth"
        data-test="metric-smooth-switch"
        density="compact"
        hide-details
        inset
        color="primary"
        :label="t('training_core.runMetrics.smooth', '平滑连线')"
        :title="t('training_core.runMetrics.smoothHint', '仅平滑连线，原始数据不变')"
      />
      <div
        v-if="charts.length > 1"
        class="metric-chart-grid__columns"
        role="group"
        :aria-label="t('training_core.runMetrics.columnsLabel', '每行列数')"
      >
        <v-btn
          v-for="col in columnOptions"
          :key="col.value"
          :variant="columns === col.value ? 'tonal' : 'text'"
          :color="columns === col.value ? 'primary' : 'default'"
          size="x-small"
          density="comfortable"
          :icon="col.icon"
          :title="col.title"
          :aria-label="col.title"
          :aria-pressed="columns === col.value"
          :data-test="`metric-cols-${col.value}`"
          @click="columns = col.value"
        />
      </div>
      <span v-if="charts.length > 1" class="metric-chart-grid__count">
        {{
          filteredCharts.length === charts.length
            ? t('training_core.runMetrics.totalCount', '共 {count} 项', { count: charts.length })
            : t('training_core.runMetrics.filteredCount', '{shown} / {total} 项', {
              shown: filteredCharts.length,
              total: charts.length,
            })
        }}
      </span>
      <slot name="toolbar-end" />
    </div>

    <div
      v-if="groupTabs.length > 1"
      class="metric-chart-grid__groups"
      role="group"
      :aria-label="t('training_core.runMetrics.groupFilter', '指标分组')"
    >
      <button
        type="button"
        class="metric-chart-grid__group-pill"
        :class="{ 'metric-chart-grid__group-pill--active': activeGroup === ALL_GROUP }"
        :aria-pressed="activeGroup === ALL_GROUP"
        data-test="metric-group-all"
        @click="activeGroup = ALL_GROUP"
      >
        <span>{{ t('training_core.runMetrics.allGroups', '全部') }}</span>
        <span class="metric-chart-grid__group-count">{{ charts.length }}</span>
      </button>
      <button
        v-for="group in groupTabs"
        :key="group.key"
        type="button"
        class="metric-chart-grid__group-pill"
        :class="{ 'metric-chart-grid__group-pill--active': activeGroup === group.key }"
        :aria-pressed="activeGroup === group.key"
        :data-test="`metric-group-${group.key}`"
        @click="activeGroup = group.key"
      >
        <span>{{ group.label }}</span>
        <span class="metric-chart-grid__group-count">{{ group.count }}</span>
      </button>
    </div>

    <div v-if="filteredCharts.length === 0" class="metric-chart-grid__no-match" data-test="metric-filter-empty">
      <span>{{ emptyText || t('training_core.runMetrics.noMatch', '没有匹配当前筛选条件的指标') }}</span>
      <v-btn v-if="hasLocalFilter" variant="text" size="small" color="primary" @click="resetFilters">
        {{ t('training_core.runMetrics.resetFilter', '重置筛选') }}
      </v-btn>
    </div>

    <div
      v-else
      class="metric-chart-grid__container"
      :class="`metric-chart-grid__container--cols-${effectiveColumns}`"
      data-test="metric-chart-grid"
    >
      <article
        v-for="(chart, idx) in filteredCharts"
        :key="chart.name"
        :ref="el => setCardRef(chart.name, el)"
        class="metric-chart-grid__card"
        :class="{ 'metric-chart-grid__card--expanded': expandedName === chart.name }"
        :aria-label="chart.name"
        :data-test="`metric-card-${chart.name}`"
      >
        <header class="metric-chart-grid__card-head">
          <div class="metric-chart-grid__card-title-wrap">
            <h4 class="metric-chart-grid__card-title" :title="chart.name">{{ chart.name }}</h4>
            <v-chip
              v-if="chart.badge"
              size="x-small"
              variant="tonal"
              color="default"
              class="metric-chart-grid__card-badge"
            >
              {{ chart.badge }}
            </v-chip>
          </div>
          <div class="metric-chart-grid__card-meta">
            <span v-if="chart.latestValue !== null" class="metric-chart-grid__card-value">
              {{ chart.latestValue }}
            </span>
            <span v-if="chart.latestStep !== null" class="metric-chart-grid__card-step">
              step {{ chart.latestStep }}
            </span>
            <v-btn
              v-if="filteredCharts.length > 1 || expandedName === chart.name"
              variant="text"
              size="x-small"
              density="comfortable"
              :icon="expandedName === chart.name ? 'mdi-arrow-collapse' : 'mdi-arrow-expand'"
              :title="expandedName === chart.name
                ? t('training_core.runMetrics.collapseChart', '恢复网格尺寸')
                : t('training_core.runMetrics.expandChart', '展开大图')"
              :aria-label="expandedName === chart.name
                ? t('training_core.runMetrics.collapseChart', '恢复网格尺寸')
                : t('training_core.runMetrics.expandChart', '展开大图')"
              :aria-expanded="expandedName === chart.name"
              :data-test="`metric-expand-${chart.name}`"
              @click="toggleExpand(chart.name)"
            />
          </div>
        </header>

        <div class="metric-chart-grid__card-body">
          <PluginChart
            v-if="isChartReady(chart.name, idx)"
            :option="chartOptions.get(chart.name) ?? {}"
            :height="chartHeight(chart.name)"
            data-test="metric-chart"
          />
          <div
            v-else
            class="metric-chart-grid__placeholder"
            :style="{ blockSize: chartHeight(chart.name) }"
            aria-hidden="true"
          />
        </div>

        <footer class="metric-chart-grid__card-footer">
          <div class="metric-chart-grid__legend">
            <span
              v-for="(s, sIdx) in chart.series"
              :key="`${chart.name}-${s.key}`"
              class="metric-chart-grid__legend-item"
            >
              <v-icon :color="COLORS[sIdx % COLORS.length]" size="8" icon="mdi-circle" aria-hidden="true" />
              <span class="metric-chart-grid__legend-name">{{ s.label }}</span>
              <strong class="metric-chart-grid__legend-value">{{ formatValue(s.lastValue) }}</strong>
            </span>
          </div>
          <span v-if="chart.statsLabel" class="metric-chart-grid__stats">
            {{ chart.statsLabel }}
          </span>
        </footer>
      </article>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch, type ComponentPublicInstance } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { metricStepAxis } from '../utils/metricStepAxis.ts'

export interface MetricChartSeries {
  key: string
  label: string
  points: Array<[number, number]>
  lastValue: number | null
  lastStep: number | null
}

export interface MetricCoverageSeries {
  name: string
  source: string
  points: Array<[number, number]>
}

export interface MetricCoverage {
  complete: boolean
  entries: MetricCoverageSeries[]
}

export interface MetricChartItem {
  name: string
  badge?: string
  series: MetricChartSeries[]
}

const props = withDefaults(defineProps<{
  charts: MetricChartItem[]
  smooth?: boolean
  defaultColumns?: 1 | 2 | 3
  showToolbar?: boolean
  defaultFocusName?: string
  emptyText?: string
}>(), {
  smooth: false,
  defaultColumns: 2,
  showToolbar: true,
  defaultFocusName: '',
  emptyText: '',
})

const emit = defineEmits<{
  'update:smooth': [value: boolean]
}>()

const { t } = useTrainingI18n()

const ALL_GROUP = '__all__'
const OTHER_GROUP = '__other__'
const DEFER_AFTER_INDEX = 6
const COLORS = ['#1976d2', '#e53935', '#43a047', '#fb8c00', '#8e24aa', '#00897b']

const searchQuery = ref('')
const activeGroup = ref(ALL_GROUP)
const columns = ref<1 | 2 | 3>(props.defaultColumns)
const expandedName = ref(props.defaultFocusName || '')
const visibleCards = ref<Set<string>>(new Set())
const cardElements = new Map<string, Element>()

const observer: IntersectionObserver | null =
  typeof window !== 'undefined' && typeof window.IntersectionObserver === 'function'
    ? new window.IntersectionObserver(
        entries => {
          let changed = false
          for (const entry of entries) {
            if (!entry.isIntersecting) continue
            const name = entry.target.getAttribute('data-metric-name')
            if (name && !visibleCards.value.has(name)) {
              visibleCards.value.add(name)
              changed = true
            }
            observer?.unobserve(entry.target)
          }
          if (changed) visibleCards.value = new Set(visibleCards.value)
        },
        { rootMargin: '200px 0px' },
      )
    : null

function setCardRef(name: string, el: Element | ComponentPublicInstance | null): void {
  const prev = cardElements.get(name)
  if (prev && prev !== el) {
    observer?.unobserve(prev)
    cardElements.delete(name)
  }
  if (el instanceof Element) {
    el.setAttribute('data-metric-name', name)
    cardElements.set(name, el)
    if (observer && !visibleCards.value.has(name)) {
      observer.observe(el)
    }
  }
}

function isChartReady(name: string, index: number): boolean {
  if (!observer || index < DEFER_AFTER_INDEX || expandedName.value === name) return true
  return visibleCards.value.has(name)
}

onBeforeUnmount(() => {
  observer?.disconnect()
  cardElements.clear()
})

const smoothModel = computed({
  get: () => props.smooth,
  set: (value: boolean) => emit('update:smooth', value),
})

const hasLocalFilter = computed(() => Boolean((searchQuery.value || '').trim()) || activeGroup.value !== ALL_GROUP)

const columnOptions = computed(() => [
  { value: 1 as const, icon: 'mdi-view-agenda-outline', title: t('training_core.runMetrics.cols1', '单列大图') },
  { value: 2 as const, icon: 'mdi-view-grid-outline', title: t('training_core.runMetrics.cols2', '双列网格') },
  { value: 3 as const, icon: 'mdi-view-comfy', title: t('training_core.runMetrics.cols3', '三列紧凑') },
])

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function extractPrefix(name: string): string | null {
  const slashIdx = name.indexOf('/')
  if (slashIdx > 0 && slashIdx < name.length - 1) return name.slice(0, slashIdx)
  const dotIdx = name.indexOf('.')
  if (dotIdx > 0 && dotIdx < name.length - 1) return name.slice(0, dotIdx)
  return null
}

interface EnrichedChart extends MetricChartItem {
  groupKey: string
  latestValue: string | null
  latestStep: number | null
  statsLabel: string
}

const enrichedCharts = computed<EnrichedChart[]>(() =>
  props.charts.map(chart => {
    const prefix = extractPrefix(chart.name)
    let latestStep: number | null = null
    let latestNumeric: number | null = null
    let minVal = Infinity
    let maxVal = -Infinity
    let totalPoints = 0
    for (const s of chart.series) {
      totalPoints += s.points.length
      if (s.lastStep !== null && (latestStep === null || s.lastStep >= latestStep)) {
        latestStep = s.lastStep
        latestNumeric = s.lastValue
      }
      for (const [, val] of s.points) {
        if (val < minVal) minVal = val
        if (val > maxVal) maxVal = val
      }
    }
    const statsLabel = totalPoints > 1 && Number.isFinite(minVal) && Number.isFinite(maxVal)
      ? `${t('training_core.runMetrics.range', '范围')} ${formatValue(minVal)} ~ ${formatValue(maxVal)}`
      : ''
    return {
      ...chart,
      groupKey: prefix ?? OTHER_GROUP,
      latestValue: chart.series.length === 1 && latestNumeric !== null ? formatValue(latestNumeric) : null,
      latestStep,
      statsLabel,
    }
  }),
)

const groupTabs = computed(() => {
  const counts = new Map<string, number>()
  let hasNamedPrefix = false
  for (const chart of enrichedCharts.value) {
    if (chart.groupKey !== OTHER_GROUP) hasNamedPrefix = true
    counts.set(chart.groupKey, (counts.get(chart.groupKey) ?? 0) + 1)
  }
  if (!hasNamedPrefix || counts.size < 2) return []
  const named = [...counts.entries()]
    .filter(([key]) => key !== OTHER_GROUP)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, count]) => ({ key, label: key, count }))
  const otherCount = counts.get(OTHER_GROUP)
  if (otherCount) {
    named.push({ key: OTHER_GROUP, label: t('training_core.runMetrics.otherGroup', '其他'), count: otherCount })
  }
  return named
})

const filteredCharts = computed(() => {
  const keyword = (searchQuery.value || '').trim().toLowerCase()
  return enrichedCharts.value.filter(chart => {
    if (activeGroup.value !== ALL_GROUP && chart.groupKey !== activeGroup.value) return false
    if (keyword && !chart.name.toLowerCase().includes(keyword)) return false
    return true
  })
})

const effectiveColumns = computed<1 | 2 | 3>(() => {
  if (filteredCharts.value.length <= 1) return 1
  return columns.value
})

function toggleExpand(name: string): void {
  expandedName.value = expandedName.value === name ? '' : name
}

function resetFilters(): void {
  searchQuery.value = ''
  activeGroup.value = ALL_GROUP
}

function chartHeight(name: string): string {
  if (expandedName.value === name) return '340px'
  if (effectiveColumns.value === 1) return '250px'
  if (effectiveColumns.value === 3) return '185px'
  return '210px'
}

function formatValue(val: number | null): string {
  if (val === null || !Number.isFinite(val)) return '-'
  const abs = Math.abs(val)
  if (abs !== 0 && (abs < 0.0001 || abs >= 1e6)) return val.toExponential(3)
  return val.toFixed(4)
}

function buildOption(chart: EnrichedChart) {
  const singleSeries = chart.series.length === 1
  const rows = chart.series.map((item, index) => {
    const color = COLORS[index % COLORS.length]
    return {
      type: 'line',
      id: item.key,
      name: item.label,
      smooth: props.smooth,
      showSymbol: item.points.length <= 1,
      symbolSize: 6,
      lineStyle: { width: 2, color },
      itemStyle: { color },
      ...(singleSeries
        ? {
            areaStyle: {
              color: {
                type: 'linear',
                x: 0,
                y: 0,
                x2: 0,
                y2: 1,
                colorStops: [
                  { offset: 0, color: `${color}22` },
                  { offset: 1, color: `${color}02` },
                ],
              },
            },
          }
        : {}),
      data: item.points,
    }
  })

  const stepAxis = metricStepAxis(rows.map(row => row.data))

  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 14, right: 24, bottom: 16, left: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      extraCssText: 'box-sizing:border-box;max-width:min(280px,100%);white-space:normal;overflow-wrap:anywhere;word-break:break-word;',
      formatter: (params: Array<{ axisValueLabel?: string; seriesName?: string; value?: [number, number] }>) => {
        const items = Array.isArray(params) ? params : [params]
        if (items.length === 0) return ''
        const header = `step ${escapeHtml(String(items[0]?.axisValueLabel ?? ''))}`
        const body = items.flatMap(item => {
          const [step, value] = Array.isArray(item?.value) ? item.value : []
          if (!Number.isSafeInteger(step) || !Number.isFinite(value)) return []
          return [`${escapeHtml(String(item?.seriesName ?? ''))} · step ${step}: ${escapeHtml(String(value))}`]
        })
        return [header, ...body].join('<br/>')
      },
    },
    legend: { show: false },
    xAxis: {
      ...stepAxis,
      nameTextStyle: { fontSize: 10 },
      axisLabel: { ...stepAxis.axisLabel, fontSize: 11 },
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
    },
    series: rows,
  }
}

/** 缓存每张图的 ECharts option，避免搜索/切列/展开单卡时触发无关图表重绘。 */
const chartOptions = computed(() => {
  const map = new Map<string, ReturnType<typeof buildOption>>()
  for (const chart of enrichedCharts.value) {
    map.set(chart.name, buildOption(chart))
  }
  return map
})

watch(
  () => props.defaultFocusName,
  val => {
    expandedName.value = val || ''
  },
)

watch(
  () => props.charts,
  next => {
    const names = new Set(next.map(item => item.name))
    if (expandedName.value && next.length > 0 && !names.has(expandedName.value)) {
      expandedName.value = ''
    }
    if (activeGroup.value !== ALL_GROUP && !groupTabs.value.some(tab => tab.key === activeGroup.value)) {
      activeGroup.value = ALL_GROUP
    }
  },
)
</script>

<style scoped>
.metric-chart-grid {
  min-inline-size: 0;
  container: metric-grid / inline-size;
}

.metric-chart-grid__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: safe center;
  gap: 8px 12px;
  margin-block-end: 12px;
}

.metric-chart-grid__search {
  flex: 1 1 200px;
  min-inline-size: min(160px, 100%);
  max-inline-size: 280px;
}

.metric-chart-grid__smooth {
  flex: 0 0 auto;
}

.metric-chart-grid__columns {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: 8px;
}

.metric-chart-grid__count {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-variant-numeric: tabular-nums;
  margin-inline-start: auto;
}

.metric-chart-grid__groups {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-block-end: 12px;
}

.metric-chart-grid__group-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid rgba(var(--v-border-color), 0.18);
  border-radius: 999px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-size: 0.75rem;
  line-height: 1.4;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.metric-chart-grid__group-pill:hover {
  background: rgba(var(--v-theme-on-surface), 0.05);
}

.metric-chart-grid__group-pill:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.metric-chart-grid__group-pill--active {
  border-color: rgba(var(--v-theme-primary), 0.48);
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.metric-chart-grid__group-count {
  font-size: 0.6875rem;
  opacity: 0.78;
  font-variant-numeric: tabular-nums;
}

.metric-chart-grid__no-match {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-block-size: 140px;
  padding: 20px 12px;
  border: 1px dashed rgba(var(--v-border-color), 0.22);
  border-radius: 10px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.875rem;
}

.metric-chart-grid__container {
  display: grid;
  gap: 12px;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.metric-chart-grid__container--cols-1 {
  grid-template-columns: minmax(0, 1fr);
}

.metric-chart-grid__container--cols-2 {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.metric-chart-grid__container--cols-3 {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

@container metric-grid (inline-size < 1020px) {
  .metric-chart-grid__container--cols-3 {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .metric-chart-grid__columns [data-test='metric-cols-3'] {
    display: none;
  }
}

@container metric-grid (inline-size < 700px) {
  .metric-chart-grid__container--cols-2,
  .metric-chart-grid__container--cols-3 {
    grid-template-columns: minmax(0, 1fr);
  }

  .metric-chart-grid__columns {
    display: none;
  }
}

.metric-chart-grid__card {
  min-inline-size: 0;
  display: flex;
  flex-direction: column;
  padding: 12px 14px 10px;
  border: 1px solid rgba(var(--v-border-color), 0.15);
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  transition: border-color 0.15s ease;
}

.metric-chart-grid__card:hover {
  border-color: rgba(var(--v-theme-primary), 0.32);
}

.metric-chart-grid__card--expanded {
  grid-column: 1 / -1;
}

.metric-chart-grid__placeholder {
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.03);
}

.metric-chart-grid__card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-block-end: 6px;
}

.metric-chart-grid__card-title-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  min-inline-size: 0;
}

.metric-chart-grid__card-title {
  margin: 0;
  font-size: 0.875rem;
  font-weight: 600;
  line-height: 1.4;
  color: rgb(var(--v-theme-on-surface));
  overflow-wrap: anywhere;
}

.metric-chart-grid__card-badge {
  flex: 0 0 auto;
}

.metric-chart-grid__card-meta {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: 0 1 auto;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.metric-chart-grid__card-value {
  font-size: 0.875rem;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
  font-variant-numeric: tabular-nums;
}

.metric-chart-grid__card-step {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-variant-numeric: tabular-nums;
}

.metric-chart-grid__card-body {
  min-inline-size: 0;
}

.metric-chart-grid__card-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 12px;
  margin-block-start: 6px;
  padding-block-start: 6px;
  border-top: 1px solid rgba(var(--v-border-color), 0.08);
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.66);
}

.metric-chart-grid__legend {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  min-inline-size: 0;
}

.metric-chart-grid__legend-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-inline-size: 0;
}

.metric-chart-grid__legend-name {
  overflow-wrap: anywhere;
}

.metric-chart-grid__legend-value {
  color: rgb(var(--v-theme-on-surface));
  font-variant-numeric: tabular-nums;
}

.metric-chart-grid__stats {
  font-size: 0.6875rem;
  color: rgba(var(--v-theme-on-surface), 0.54);
  font-variant-numeric: tabular-nums;
}
</style>
