<template>
  <section class="run-comparison-panel" :aria-label="t('training_core.runList.comparison.title', '实验记录对比')">
    <header class="run-comparison-panel__header">
      <div class="d-flex align-center ga-2">
        <v-avatar color="primary" variant="tonal" size="34">
          <v-icon icon="mdi-compare-horizontal" size="19" />
        </v-avatar>
        <div>
          <h2 class="text-subtitle-1 mb-0">{{ comparisonTitle }}</h2>
          <div class="text-caption text-medium-emphasis">
            {{ t('training_core.runList.comparison.readOnly', '只读对比，数据来自实验追踪服务') }}
          </div>
        </div>
      </div>
      <v-btn
        v-if="result"
        variant="text"
        color="primary"
        size="small"
        :aria-label="t('training_core.runList.comparison.clear', '清空对比')"
        @click="$emit('clear')"
      >
        {{ t('training_core.runList.comparison.clear', '清空对比') }}
      </v-btn>
    </header>

    <div v-if="loading" class="run-comparison-panel__state">
      <v-progress-linear indeterminate color="primary" class="mb-4" />
      <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>
    <v-alert v-else-if="error" type="error" variant="tonal" class="ma-4">
      {{ error }}
    </v-alert>
    <div v-else-if="!result" class="run-comparison-panel__state">
      <v-icon icon="mdi-select-compare" size="28" color="primary" />
      <strong class="text-body-1 mt-3">{{ t('training_core.runList.comparison.selectHint', '选择至少 2 条记录开始对比') }}</strong>
    </div>
    <template v-else>
      <div class="run-comparison-panel__runs">
        <article v-for="(run, index) in result.runs" :key="run.id" class="run-comparison-panel__run-chip">
          <span class="run-comparison-panel__dot" :style="{ backgroundColor: colors[index % colors.length] }" />
          <span class="text-body-2 text-truncate" :title="displayRunName(run)">{{ displayRunName(run) }}</span>
          <v-chip size="x-small" :color="statusColor(run.status)" variant="tonal">{{ statusLabel(run.status) }}</v-chip>
        </article>
      </div>

      <section v-if="result.params.length" class="run-comparison-panel__section">
        <div class="run-comparison-panel__section-title">
          <span>{{ t('training_core.runList.comparison.params', '参数差异') }}</span>
          <span class="text-caption text-medium-emphasis">{{ result.params.length }} {{ t('training_core.runList.comparison.fields', '项') }}</span>
        </div>
        <div class="run-comparison-panel__table-wrap" tabindex="0" role="region" :aria-label="comparisonTitle">
          <table class="run-comparison-panel__table">
            <thead>
              <tr>
                <th>{{ t('training_core.runList.comparison.parameter', '参数') }}</th>
                <th v-for="run in result.runs" :key="run.id" :title="displayRunName(run)">{{ displayRunName(run) }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in result.params" :key="row.key">
                <th>{{ row.key }}</th>
                <td v-for="run in result.runs" :key="run.id" class="font-mono">{{ valueForRun(row.values, run.id) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="result.tags.length" class="run-comparison-panel__section">
        <div class="run-comparison-panel__section-title">{{ t('training_core.runList.comparison.tags', '标签') }}</div>
        <div class="run-comparison-panel__tags-grid">
          <div v-for="(run, index) in result.runs" :key="run.id" class="run-comparison-panel__tag-column">
            <div class="text-caption text-medium-emphasis mb-2">{{ displayRunName(run) }}</div>
            <div class="d-flex flex-wrap ga-1">
              <v-chip v-for="tag in tagsForRun(run.id)" :key="`${tag.key}-${tag.value}`" size="x-small" variant="tonal">
                {{ tag.key }}={{ tag.value }}
              </v-chip>
              <span v-if="tagsForRun(run.id).length === 0" class="text-caption text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span>
            </div>
          </div>
        </div>
      </section>

      <section v-if="result.metrics.length" class="run-comparison-panel__section">
        <div class="run-comparison-panel__section-title">{{ t('training_core.runList.comparison.metrics', '历史指标对比') }}</div>
        <div class="run-comparison-panel__metric-grid">
          <article v-for="metric in result.metrics" :key="metric.name" class="run-comparison-panel__metric-card">
            <header class="d-flex align-center justify-space-between ga-2 mb-2">
              <strong class="text-body-2 text-truncate" :title="metric.name">{{ metric.name }}</strong>
              <span class="text-caption text-medium-emphasis">{{ directionLabel(metric.direction) }}</span>
            </header>
            <PluginChart
              v-if="metric.per_run.some(series => numericPoints(series).length > 0)"
              :option="metricOption(metric)"
              height="220px"
            />
            <div v-else class="run-comparison-panel__chart-empty text-caption text-medium-emphasis">
              {{ t('training_core.runList.comparison.noPoints', '该指标暂无可绘制的数值样本') }}
            </div>
            <div class="run-comparison-panel__legend">
              <span v-for="(series, index) in metric.per_run" :key="`${metric.name}-legend-${series.run_id}`" class="text-caption">
                <i class="run-comparison-panel__legend-dot" :style="{ backgroundColor: colors[index % colors.length] }" />
                {{ runNameById(series.run_id) }}
                <strong>{{ lastValue(series) }}</strong>
              </span>
            </div>
          </article>
        </div>
      </section>

      <section v-if="result.metrics.length" class="run-comparison-panel__section">
        <div class="run-comparison-panel__section-title">{{ t('training_core.runList.comparison.summary', '指标摘要') }}</div>
        <div class="run-comparison-panel__table-wrap" tabindex="0" role="region" :aria-label="comparisonTitle">
          <table class="run-comparison-panel__table run-comparison-panel__summary-table">
            <thead>
              <tr>
                <th>{{ t('training_core.runList.comparison.metric', '指标') }}</th>
                <th v-for="run in result.runs" :key="run.id" :title="displayRunName(run)">{{ displayRunName(run) }}</th>
                <th>{{ t('training_core.runList.comparison.best', '最佳') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="metric in result.metrics" :key="`summary-${metric.name}`">
                <th>{{ metric.name }}</th>
                <td v-for="run in result.runs" :key="run.id" class="font-mono">{{ latestMetricValue(metric, run.id) }}</td>
                <td class="text-success font-mono">{{ bestMetricValue(metric) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <footer class="run-comparison-panel__footer">
        <v-btn variant="outlined" color="primary" prepend-icon="mdi-open-in-new" @click="$emit('open-run', result.runs[0]?.id || '')">
          {{ t('training_core.runList.comparison.openRun', '查看 Run 详情') }}
        </v-btn>
      </footer>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatDistinctRunDisplayName, type RunDisplayIdentity } from '../utils/runTracking.ts'
import type {
  ComparisonMetric,
  ComparisonSeries,
  ComparisonValue,
  RunComparisonResponse,
  TrackingRunListItem,
} from '../utils/runTracking.ts'

const props = defineProps<{
  result: RunComparisonResponse | null
  selectedRuns: TrackingRunListItem[]
  loading: boolean
  error: string
}>()

defineEmits<{
  clear: []
  'open-run': [runId: string]
}>()

const { t } = useTrainingI18n()
const colors = ['#1976d2', '#8e24aa', '#00897b', '#fb8c00', '#e53935', '#5e35b1']

/**
 * 构造单个指标的对比图 option。
 *
 * 多 run 叠加只描线不填面积，避免互相遮挡；横轴为训练步。
 *
 * @param metric 指标对比数据。
 * @returns ECharts option。
 */
function metricOption(metric: ComparisonMetric): Record<string, unknown> {
  const series = metric.per_run.map((item, index) => ({
    type: 'line',
    name: runNameById(item.run_id),
    smooth: true,
    showSymbol: false,
    sampling: 'lttb',
    lineStyle: { width: 3, color: colors[index % colors.length] },
    itemStyle: { color: colors[index % colors.length] },
    data: numericPoints(item).map(point => [point.step, point.value]),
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
      splitLine: { lineStyle: { color: 'rgba(128,128,128,0.16)' } },
    },
    series,
  }
}

const comparisonTitle = computed(() => {
  const count = props.result?.runs.length ?? props.selectedRuns.length
  return t('training_core.runList.comparison.titleCount', '比较 {count} 条记录', { count })
})

function displayRunName(run: RunDisplayIdentity): string {
  return formatDistinctRunDisplayName(run, props.result?.runs ?? [], t('training_core.runList.unnamed', '未命名记录'))
}

function runNameById(runId: string): string {
  const index = props.result?.runs.findIndex(run => run.id === runId) ?? -1
  const run = index >= 0 ? props.result?.runs[index] : undefined
  return displayRunName(run ?? { id: runId, name: '' })
}

function valueForRun(values: ComparisonValue[], runId: string): string {
  return values.find(item => item.run_id === runId)?.value || t('training_core.common.empty', '-')
}

function tagsForRun(runId: string): Array<{ key: string; value: string }> {
  return (props.result?.tags || [])
    .map(row => ({ key: row.key, value: valueForRun(row.values, runId) }))
    .filter(row => row.value !== '-')
}

function statusColor(status: string): string {
  if (status === 'finished') return 'success'
  if (status === 'running') return 'info'
  if (status === 'failed' || status === 'killed') return 'error'
  if (status === 'cancelled') return 'warning'
  return 'default'
}

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    running: 'running', finished: 'finished', failed: 'failed', cancelled: 'cancelled', killed: 'killed',
  }
  const key = labels[status] || 'unknown'
  return t(`training_core.runList.statuses.${key}`, status)
}

function directionLabel(direction: string): string {
  return direction === 'minimize'
    ? t('training_core.runList.comparison.minimize', '越低越好')
    : t('training_core.runList.comparison.maximize', '越高越好')
}

function numericPoints(series: ComparisonSeries): Array<{ step: number; value: number }> {
  return series.points
    .map(point => ({ step: point.step, value: Number(point.value) }))
    .filter(point => Number.isFinite(point.value))
}

function lastValue(series: ComparisonSeries): string {
  const value = series.points.at(-1)?.value
  if (!value) return t('training_core.common.empty', '-')
  const numeric = Number(value)
  return Number.isFinite(numeric) ? numeric.toFixed(4) : value
}

function findSeries(metric: ComparisonMetric, runId: string): ComparisonSeries | undefined {
  return metric.per_run.find(series => series.run_id === runId)
}

function latestMetricValue(metric: ComparisonMetric, runId: string): string {
  const series = findSeries(metric, runId)
  return series ? lastValue(series) : t('training_core.common.empty', '-')
}

function bestMetricValue(metric: ComparisonMetric): string {
  const ranking = props.result?.rankings[metric.name]
  if (!ranking?.best_run_id) return t('training_core.common.empty', '-')
  return `${runNameById(ranking.best_run_id)} · ${ranking.items[0]?.value || '-'}`
}
</script>

<style scoped>
.run-comparison-panel {
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
}

.run-comparison-panel__header,
.run-comparison-panel__section-title,
.run-comparison-panel__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.run-comparison-panel__header {
  padding: 1rem 1.1rem;
  border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
}

.run-comparison-panel__state {
  display: flex;
  min-height: 0;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 1rem 1.1rem;
  text-align: center;
}

.run-comparison-panel__runs {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.6rem;
  padding: 1rem 1.1rem 0;
}

.run-comparison-panel__run-chip > .text-truncate { flex: 1; min-width: 0; }
.run-comparison-panel__run-chip > :deep(.v-chip) { flex: none; }
.run-comparison-panel__run-chip {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 0.45rem;
  padding: 0.6rem 0.7rem;
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 0.45rem;
  background: rgb(var(--v-theme-surface));
}

.run-comparison-panel__dot,
.run-comparison-panel__legend-dot {
  display: inline-block;
  flex: 0 0 auto;
  border-radius: 999px;
}

.run-comparison-panel__dot {
  width: 0.55rem;
  height: 0.55rem;
}

.run-comparison-panel__section {
  padding: 1rem 1.1rem 0;
}

.run-comparison-panel__section-title {
  margin-bottom: 0.65rem;
  font-size: 0.875rem;
  font-weight: 600;
}

.run-comparison-panel__table-wrap {
  overflow-x: auto;
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 0.45rem;
}

.run-comparison-panel__table {
  width: 100%;
  min-width: 430px;
  table-layout: fixed;
  border-collapse: collapse;
  font-size: 0.8125rem;
}

.run-comparison-panel__table th,
.run-comparison-panel__table td {
  padding: 0.6rem 0.65rem;
  border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
  text-align: left;
  vertical-align: top;
}

.run-comparison-panel__table thead th {
  background: rgb(var(--v-theme-surface-variant));
  color: rgb(var(--v-theme-on-surface-variant));
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.run-comparison-panel__table tbody tr:last-child th,
.run-comparison-panel__table tbody tr:last-child td {
  border-bottom: 0;
}

.run-comparison-panel__table th:first-child {
  max-width: 12rem;
  overflow-wrap: anywhere;
}

.run-comparison-panel__tags-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.75rem;
}

.run-comparison-panel__tag-column {
  min-width: 0;
  padding: 0.7rem;
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 0.45rem;
  background: rgb(var(--v-theme-surface));
}

.run-comparison-panel__metric-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.75rem;
}

.run-comparison-panel__metric-card {
  min-width: 0;
  padding: 0.75rem;
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 0.45rem;
  background: rgb(var(--v-theme-surface));
}

.run-comparison-panel__chart-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 120px;
}

.run-comparison-panel__legend {
  display: flex;
  flex-wrap: wrap;
  gap: 0.65rem;
  color: rgb(var(--v-theme-on-surface-variant));
}

.run-comparison-panel__legend-dot {
  width: 0.5rem;
  height: 0.5rem;
  margin-right: 0.25rem;
}

.run-comparison-panel__footer {
  padding: 1rem 1.1rem 1.1rem;
}

@media (max-width: 900px) {
  .run-comparison-panel__metric-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 599px) {
  .run-comparison-panel__runs,
  .run-comparison-panel__tags-grid {
    grid-template-columns: 1fr;
  }

  .run-comparison-panel__header,
  .run-comparison-panel__section,
  .run-comparison-panel__footer {
    padding-left: 0.75rem;
    padding-right: 0.75rem;
  }

  .run-comparison-panel__header {
    align-items: flex-start;
  }

  .run-comparison-panel__table {
    min-width: 360px;
  }
}
</style>
