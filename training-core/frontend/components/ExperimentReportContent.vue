<template>
  <div class="report-document">
    <section id="report-summary" class="report-document__section">
      <div class="report-document__heading-row">
        <div>
          <p class="text-caption text-medium-emphasis mb-1">{{ t('training_core.reportWorkspace.readOnlyLabel', '只读报告快照') }}</p>
          <h2 class="report-document__title">{{ snapshot.title || report.title }}</h2>
        </div>
        <span class="report-document__status">
          <i class="report-document__status-dot" />
          {{ t('training_core.reportWorkspace.generatedStatus', '已生成') }}
        </span>
      </div>
      <div class="report-document__meta">
        <span>{{ t('training_core.reportWorkspace.generatedAt', '生成时间') }}：{{ formatTime(report.created_at) }}</span>
        <span>{{ t('training_core.reportWorkspace.format', '格式') }}：{{ report.format }}</span>
        <span>{{ t('training_core.reportWorkspace.size', '大小') }}：{{ formatSize(report.size_bytes) }}</span>
      </div>
      <p class="report-document__lead">
        {{ overviewText }}
      </p>
    </section>

    <section id="report-experiment" class="report-document__section">
      <div class="report-document__section-title-row">
        <h3>{{ t('training_core.reportWorkspace.experimentSection', '实验信息') }}</h3>
      </div>
      <dl class="report-facts">
        <div>
          <dt>{{ t('training_core.reportWorkspace.experimentName', '实验名称') }}</dt>
          <dd>{{ snapshot.experiment?.name || t('training_core.reportWorkspace.projectScope', '当前项目报告') }}</dd>
        </div>
        <div>
          <dt>{{ t('training_core.reportWorkspace.source', '数据来源') }}</dt>
          <dd>{{ sourceText }}</dd>
        </div>
        <div>
          <dt>{{ t('training_core.reportWorkspace.metricCount', '对比指标') }}</dt>
          <dd>{{ comparison?.metrics.length ?? 0 }}</dd>
        </div>
      </dl>
    </section>

    <section id="report-comparison" class="report-document__section">
      <div class="report-document__section-title-row">
        <div>
          <h3>{{ t('training_core.reportWorkspace.comparisonSection', '运行对比') }}</h3>
          <p class="text-caption text-medium-emphasis mb-0">
            {{ t('training_core.reportWorkspace.comparisonHint', '以下内容来自报告生成时保存的 Run、参数、标签和指标快照。') }}
          </p>
        </div>
      </div>
      <div v-if="comparison && comparison.runs.length > 0" class="report-comparison-table-wrap">
        <table class="report-comparison-table">
          <thead>
            <tr>
              <th>{{ t('training_core.reportWorkspace.metric', '指标') }}</th>
              <th v-for="run in comparison.runs" :key="run.id">{{ formatRunDisplayName(run, t('training_core.runList.unnamed', '未命名记录')) }}</th>
              <th>{{ t('training_core.reportWorkspace.bestRun', '最佳运行') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="metric in comparison.metrics" :key="metric.name">
              <th>{{ metric.name }}</th>
              <td v-for="run in comparison.runs" :key="`${metric.name}-${run.id}`">
                {{ formatMetricValue(finalMetricValue(metric, run.id)) }}
              </td>
              <td class="report-comparison-table__best">{{ bestRunName(metric.name) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="report-document__empty">
        <span>{{ t('training_core.reportWorkspace.noComparison', '该报告没有保存 Run 对比数据。') }}</span>
      </div>
    </section>

    <section id="report-charts" class="report-document__section">
      <div class="report-document__section-title-row">
        <h3>{{ t('training_core.reportWorkspace.chartsSection', '训练曲线') }}</h3>
      </div>
      <div v-if="comparison && comparison.metrics.length > 0" class="report-charts">
        <ExperimentReportMetricChart
          v-for="metric in comparison.metrics"
          :key="metric.name"
          :metric="metric"
          :runs="comparison.runs"
        />
      </div>
      <div v-else class="report-document__empty">
        {{ t('training_core.reportWorkspace.noCharts', '暂无可绘制的指标曲线。') }}
      </div>
    </section>

    <section id="report-conclusion" class="report-document__section">
      <div class="report-document__section-title-row">
        <h3>{{ t('training_core.reportWorkspace.resultSection', '结果摘要') }}</h3>
      </div>
      <ul v-if="resultFacts.length > 0" class="report-result-list">
        <li v-for="fact in resultFacts" :key="fact">{{ fact }}</li>
      </ul>
      <p v-else class="report-document__empty mb-0">
        {{ t('training_core.reportWorkspace.noResultFacts', '该报告没有可结构化展示的指标结果，仍可查看原始 Markdown。') }}
      </p>
    </section>

    <section id="report-parameters" class="report-document__section">
      <div class="report-document__section-title-row">
        <h3>{{ t('training_core.reportWorkspace.parametersSection', '参数与标签') }}</h3>
      </div>
      <div v-if="parameterRows.length > 0 || tagRows.length > 0" class="report-key-groups">
        <div v-if="parameterRows.length > 0" class="report-key-group">
          <h4>{{ t('training_core.reportWorkspace.parameters', '参数') }}</h4>
          <div class="report-key-table-wrap" tabindex="0" :aria-label="t('training_core.reportWorkspace.parameters')">
            <table class="report-key-table">
              <thead>
                <tr>
                  <th>{{ t('training_core.reportWorkspace.parameters') }}</th>
                  <th v-for="run in comparison?.runs" :key="run.id">{{ formatRunDisplayName(run, t('training_core.runList.unnamed', '未命名记录')) }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in parameterRows" :key="`param-${row.key}`">
                  <th>{{ row.key }}</th>
                  <td v-for="value in row.values" :key="`${row.key}-${value.run_id}`">{{ value.value || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <div v-if="tagRows.length > 0" class="report-key-group">
          <h4>{{ t('training_core.reportWorkspace.tags', '标签') }}</h4>
          <div class="report-tags">
            <span v-for="row in tagRows" :key="`tag-${row.key}`" class="report-tag">
              {{ row.key }}: {{ row.values.map(value => value.value).filter(Boolean).join(' · ') || '—' }}
            </span>
          </div>
        </div>
      </div>
      <div v-else class="report-document__empty">
        {{ t('training_core.reportWorkspace.noParameters', '该报告没有保存参数或标签对比数据。') }}
      </div>
    </section>

    <section id="report-raw" class="report-document__section report-document__raw-section">
      <div class="report-document__section-title-row">
        <h3>{{ t('training_core.reportWorkspace.rawSection', '原始报告内容') }}</h3>
      </div>
      <pre class="report-document__markdown">{{ snapshot.markdown }}</pre>
    </section>
  </div>
</template>

<script setup lang="ts">
import { formatRunDisplayName } from '../utils/runTracking.ts'
import { computed } from 'vue'
import ExperimentReportMetricChart from './ExperimentReportMetricChart.vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type {
  ExperimentReportRecord,
  ReportKeyComparison,
  ReportMetricComparison,
  ReportSnapshot,
} from '../utils/experimentReport.ts'

const props = defineProps<{
  report: ExperimentReportRecord
  snapshot: ReportSnapshot
}>()

const { t } = useTrainingI18n()
const comparison = computed(() => props.snapshot.comparison)
const parameterRows = computed<ReportKeyComparison[]>(() => (comparison.value?.params ?? []).map(row => ({
  key: row.key,
  values: (comparison.value?.runs ?? []).map(run => ({
    run_id: run.id,
    value: row.values.find(value => value.run_id === run.id)?.value ?? '',
  })),
})))
const tagRows = computed<ReportKeyComparison[]>(() => comparison.value?.tags ?? [])

const overviewText = computed(() => {
  const runCount = comparison.value?.runs.length ?? 0
  const metricCount = comparison.value?.metrics.length ?? 0
  if (runCount > 0 && metricCount > 0) {
    return t('training_core.reportWorkspace.overviewWithMetrics', '本报告保存了 {runs} 条记录的 {metrics} 项指标对比，可用于回看生成时的训练结果。', {
      runs: runCount,
      metrics: metricCount,
    })
  }
  return t('training_core.reportWorkspace.overviewWithoutMetrics', '本报告由 Training Core 根据当前项目授权数据生成，正文与结构化快照均为只读。')
})

const sourceText = computed(() => {
  if (comparison.value && comparison.value.runs.length > 0) {
    return t('training_core.reportWorkspace.trackingSnapshot', '实验记录快照')
  }
  return t('training_core.reportWorkspace.reportGenerator', 'Training Core 报告生成器')
})

const resultFacts = computed(() => {
  const facts: string[] = []
  const currentComparison = comparison.value
  if (!currentComparison) return facts
  for (const metric of currentComparison.metrics) {
    const ranking = currentComparison.rankings[metric.name]
    const bestRun = currentComparison.runs.find(run => run.id === ranking?.best_run_id)
    const bestValue = ranking ? ranking.items.find(item => item.run_id === bestRun?.id)?.value : undefined
    if (bestRun && bestValue !== undefined) {
      facts.push(t('training_core.reportWorkspace.bestMetricFact', '{metric} 的最佳 Run 为 {run}，末值 {value}。', {
        metric: metric.name,
        run: bestRun.name,
        value: formatMetricValue(bestValue),
      }))
    }
  }
  return facts
})

function finalMetricValue(metric: ReportMetricComparison, runId: string): number | null {
  const series = metric.per_run.find(item => item.run_id === runId)
  const point = series?.points.at(-1)
  return point?.value ?? null
}

function bestRunName(metricName: string): string {
  const ranking = comparison.value?.rankings[metricName]
  return comparison.value?.runs.find(run => run.id === ranking?.best_run_id)?.name
    || t('training_core.reportWorkspace.notAvailable', '—')
}

function formatMetricValue(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return '—'
  if (Math.abs(value) >= 100) return value.toFixed(2)
  if (Math.abs(value) >= 1) return value.toFixed(4)
  return value.toFixed(6).replace(/0+$/, '').replace(/\.$/, '')
}

function formatSize(bytes: number): string {
  if (!bytes) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1048576).toFixed(1)} MB`
}

function formatTime(value?: string | null): string {
  if (!value) return '—'
  return new Date(value).toLocaleString()
}
</script>

<style scoped>
.report-document {
  min-width: 0;
  padding: 18px 18px 36px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.report-document__section + .report-document__section {
  margin-top: 20px;
}

.report-document__heading-row,
.report-document__section-title-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.report-document__title {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: clamp(1.35rem, 2.2vw, 1.65rem);
  line-height: 1.25;
}

.report-document__status {
  display: inline-flex;
  align-items: center;
  flex: 0 0 auto;
  gap: 6px;
  color: rgb(var(--v-theme-success));
  font-size: 12px;
  white-space: nowrap;
}

.report-document__status-dot {
  width: 9px;
  height: 9px;
  border: 2px solid rgb(var(--v-theme-success));
  border-radius: 50%;
}

.report-document__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  margin-top: 8px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
}

.report-document__lead {
  max-width: 900px;
  margin: 14px 0 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  line-height: 1.6;
}

.report-document__section-title-row {
  align-items: baseline;
  margin-bottom: 8px;
}

.report-document__section h3 {
  margin: 0;
  font-size: 1rem;
}

.report-document__section h4 {
  margin: 0 0 8px;
  font-size: .875rem;
}

.report-facts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin: 0;
}

.report-facts > div {
  padding: 10px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .12));
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), .035);
}

.report-facts dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
}

.report-facts dd {
  margin: 4px 0 0;
  overflow-wrap: anywhere;
  font-size: 14px;
}

.report-comparison-table-wrap,
.report-key-table-wrap {
  overflow-x: auto;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .12));
  border-radius: 8px;
}

.report-comparison-table,
.report-key-table {
  width: 100%;
  min-width: 560px;
  border-collapse: collapse;
  font-size: 12px;
}

.report-comparison-table th,
.report-comparison-table td,
.report-key-table th,
.report-key-table td {
  padding: 7px 9px;
  border-bottom: 1px solid rgba(var(--v-border-color), .12);
  text-align: left;
  white-space: nowrap;
}

.report-comparison-table thead th {
  background: rgba(var(--v-theme-primary), .045);
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
}

.report-key-table thead th {
  width: auto;
  max-width: 160px;
  white-space: normal;
  overflow-wrap: anywhere;
}

.report-comparison-table tbody tr:last-child th,
.report-comparison-table tbody tr:last-child td,
.report-key-table tr:last-child th,
.report-key-table tr:last-child td {
  border-bottom: 0;
}

.report-comparison-table__best {
  color: rgb(var(--v-theme-success));
  font-weight: 600;
}

.report-document__empty {
  padding: 16px;
  border: 1px dashed rgba(var(--v-border-color), .24);
  border-radius: 8px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
}

.report-charts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.report-key-groups {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.report-key-group {
  min-width: 0;
}

.report-key-table {
  min-width: 320px;
}

.report-key-table th {
  width: 34%;
  color: rgb(var(--v-theme-on-surface-variant));
  font-weight: 500;
}

.report-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.report-tag {
  max-width: 100%;
  padding: 5px 9px;
  border: 1px solid rgba(var(--v-border-color), .18);
  border-radius: 6px;
  background: rgba(var(--v-theme-primary), .045);
  color: rgb(var(--v-theme-on-surface));
  font-size: 12px;
  overflow-wrap: anywhere;
}

.report-result-list {
  margin: 0;
  padding-left: 20px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  line-height: 1.8;
}

.report-document__markdown {
  max-height: 360px;
  margin: 0;
  padding: 16px;
  overflow: auto;
  border: 1px solid rgba(var(--v-border-color), .16);
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), .025);
  color: rgb(var(--v-theme-on-surface));
  font: 12px/1.65 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

@media (max-width: 900px) {
  .report-document {
    padding: 22px 20px 28px;
  }

  .report-facts,
  .report-key-groups,
  .report-charts {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 767px) {
  .report-document {
    padding: 20px 16px 28px;
  }

  .report-document__heading-row {
    display: block;
  }

  .report-document__status {
    margin-top: 10px;
  }

  .report-document__meta {
    display: grid;
    gap: 4px;
  }

  .report-document__section + .report-document__section {
    margin-top: 22px;
  }
}
</style>
