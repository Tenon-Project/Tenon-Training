<template>
  <section v-if="study" class="sm-detail-panel sm-detail-panel--scrollable hpo-detail" :aria-label="t('training_core.hpo.detailPanel.ariaLabel')">
      <header class="sm-detail-panel__header">
      <PluginSheetHandle v-if="mobile" :label="t('training_core.sheet.close')" @close="$emit('close')" />
      <div class="sm-detail-panel__heading d-block flex-grow-1">
        <PluginExpandableTitle :title="study.name" :reset-key="study.id" collapsible :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" />
        <div class="hpo-detail__meta">
          <v-chip size="small" :color="stateColor(study.state)" variant="tonal">{{ stateLabel(study.state) }}</v-chip>
          <span>{{ t('training_core.hpo.detailPanel.createdAt', { value: formatDateTime(study.created_at) }) }}</span>
          <span>{{ t('training_core.hpo.detailPanel.objective', { value: study.objective_metric }) }}</span>
        </div>
      <v-alert v-if="study.state === 'pending_approval' && study.approval_id" type="info" variant="tonal">
        {{ t('training_core.hpo.detailPanel.pendingRef', { id: study.approval_id }) }}
        <v-btn to="/guard" variant="text">{{ t('training_core.hpo.detailPanel.openGuard') }}</v-btn>
      </v-alert>
      <div class="hpo-detail__header-actions">
        <v-btn
          v-if="canWrite && study.state === 'running'"
          variant="outlined"
          color="warning"
          prepend-icon="mdi-pause"
          :disabled="actionBusy || actionsDisabled"
          :loading="actionBusy"
          @click="$emit('pause')"
        >{{ t('training_core.hpo.pause') }}</v-btn>
        <v-btn
          v-else-if="canWrite && !isTerminal"
          variant="outlined"
          color="primary"
          prepend-icon="mdi-play"
          :disabled="actionBusy || actionsDisabled || !startConfigured"
          :loading="actionBusy"
          @click="$emit('start')"
        >{{ t('training_core.hpo.start') }}</v-btn>
        <v-btn
          v-if="canWrite && !isTerminal"
          variant="outlined"
          color="error"
          prepend-icon="mdi-stop"
          :disabled="actionBusy || actionsDisabled"
          :loading="actionBusy"
          @click="$emit('cancel')"
        >{{ t('training_core.hpo.cancel') }}</v-btn>
      </div>
      </div>
      <div class="sm-detail-panel__tools">
        <v-btn icon="mdi-close" variant="text" size="small" :aria-label="t('training_core.common.actions.close')" :title="t('training_core.common.actions.close')" @click="$emit('close')" />
      </div>
      </header>
    <div class="sm-detail-panel__body">
      <v-alert v-if="actionError" type="error" variant="tonal" density="compact" class="mb-4 hpo-detail__action-error">{{ actionError }}</v-alert>
      <v-alert v-if="canWrite && !isTerminal && !startConfigured" type="warning" variant="tonal" density="compact" class="mb-4">{{ t('training_core.hpo.resources.startUnavailable') }}</v-alert>
      <v-progress-linear v-if="loading" indeterminate color="primary" class="mb-4" :aria-label="t('training_core.common.loading')" />
    <div class="hpo-detail__overview">
      <v-alert v-if="error" type="error" variant="tonal" density="compact" class="mb-4">
        <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
          <span>{{ error }}</span>
          <v-btn variant="text" color="error" :loading="loading" @click="$emit('retry')">{{ t('training_core.hpo.detailPanel.retry') }}</v-btn>
        </div>
      </v-alert>

      <div class="hpo-detail__summary-grid">
      <article class="hpo-detail__summary-card">
        <span>{{ t('training_core.hpo.detailPanel.progress') }}</span>
        <strong>{{ completedCount }} / {{ study.max_trials }}</strong>
        <v-progress-linear :model-value="progressPercent" color="primary" height="7" rounded />
        <small>{{ progressPercent }}%</small>
      </article>
      <article class="hpo-detail__summary-card">
        <span>{{ t('training_core.hpo.detailPanel.bestObjective', { value: study.objective_metric }) }}</span>
        <strong>{{ bestObjective }}</strong>
        <small>{{ bestTrialLabel }}</small>
      </article>
      <article class="hpo-detail__summary-card">
        <span>{{ t('training_core.hpo.detailPanel.currentTrial') }}</span>
        <strong>{{ activeTrial ? t('training_core.hpo.detailPanel.trialLabel', { no: activeTrial.trial_no }) : t('training_core.hpo.detailPanel.none') }}</strong>
        <small>{{ activeTrial ? stateLabel(activeTrial.state) : t('training_core.hpo.detailPanel.noActiveTrial') }}</small>
      </article>
      <article class="hpo-detail__summary-card">
        <span>{{ t('training_core.hpo.detailPanel.concurrent') }}</span>
        <strong>{{ study.max_concurrent_trials }}</strong>
        <small>{{ t('training_core.hpo.detailPanel.concurrentHint') }}</small>
      </article>
      </div>

      <div class="hpo-detail__two-column">
      <section class="hpo-detail__section">
        <div class="hpo-detail__section-heading">
          <h3>{{ t('training_core.hpo.searchSpace') }}</h3>
          <span>{{ t('training_core.hpo.detailPanel.strategy', { value: strategyLabel(study.strategy) }) }}</span>
        </div>
        <div v-if="searchSpaceRows.length" class="hpo-detail__search-space">
          <div class="hpo-detail__search-row hpo-detail__search-row--heading">
            <span>{{ t('training_core.hpo.parameterName') }}</span>
            <span>{{ t('training_core.hpo.parameterType') }}</span>
            <span>{{ t('training_core.hpo.parameterValues') }}</span>
          </div>
          <div v-for="row in searchSpaceRows" :key="row.name" class="hpo-detail__search-row">
            <strong>{{ row.name }}</strong>
            <span>{{ row.type }}</span>
            <span class="text-wrap-anywhere">{{ row.values }}</span>
          </div>
        </div>
        <div v-else class="hpo-detail__empty">{{ t('training_core.hpo.detailPanel.noSearchSpace') }}</div>
      </section>

      <section class="hpo-detail__section">
        <div class="hpo-detail__section-heading">
          <h3>{{ t('training_core.hpo.jobConfiguration') }}</h3>
          <span>{{ t('training_core.hpo.detailPanel.direction', { value: directionLabel(study.direction) }) }}</span>
        </div>
        <dl class="hpo-detail__facts">
          <div><dt>{{ t('training_core.hpo.entrypoint') }}</dt><dd>{{ jobConfig.entrypoint }}</dd></div>
          <div><dt>{{ t('training_core.jobSubmit.fields.version') }}</dt><dd>{{ t(jobConfig.environmentConfigured ? 'training_core.hpo.resources.referenceConfigured' : 'training_core.common.unset') }}</dd></div>
          <div><dt>{{ t('training_core.hpo.trialGpuCount') }}</dt><dd>{{ jobConfig.gpuCount }}</dd></div>
          <div v-if="study.strategy === 'asha'"><dt>{{ t('training_core.hpo.detailPanel.asha') }}</dt><dd>{{ study.asha_num_rungs }} / {{ study.asha_divisor }} / {{ study.asha_rung_interval }}</dd></div>
        </dl>
      </section>
      </div>
    </div>

    <div class="hpo-detail__results-grid">
      <section class="hpo-detail__section hpo-detail__trials">
        <div class="hpo-detail__section-heading">
          <div>
            <h3>{{ t('training_core.hpo.trialsTitle') }}</h3>
            <span>{{ t('training_core.hpo.detailPanel.trialsSummary', { count: trials.length }) }}</span>
          </div>
          <v-btn icon="mdi-refresh" variant="text" size="small" :title="t('training_core.common.actions.refresh')" :loading="trialsLoading" @click="$emit('retry-trials')" />
        </div>
        <v-alert v-if="trialsError" type="error" variant="tonal" density="compact" class="mb-3">
          <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
            <span>{{ trialsError }}</span>
            <v-btn variant="text" color="error" :loading="trialsLoading" @click="$emit('retry-trials')">{{ t('training_core.hpo.detailPanel.retry') }}</v-btn>
          </div>
        </v-alert>
        <div v-else-if="trialsLoading && !trials.length" class="hpo-detail__loading">
          <v-progress-circular indeterminate size="22" color="primary" />
          <span>{{ t('training_core.hpo.detailPanel.loadingTrials') }}</span>
        </div>
        <template v-else>
          <v-table v-if="trials.length" density="compact" class="sm-list-table hpo-detail__trial-table">
            <thead>
              <tr>
                <th>{{ t('training_core.hpo.trialNo') }}</th>
                <th>{{ t('training_core.hpo.state') }}</th>
                <th>{{ t('training_core.hpo.params') }}</th>
                <th>{{ t('training_core.hpo.objectiveValue') }}</th>
                <th>{{ t('training_core.hpo.rung') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="trial in visibleTrials" :key="trial.id">
                <td>
                  <div>{{ t('training_core.hpo.detailPanel.trialLabel', { no: trial.trial_no }) }}</div>
                  <router-link
                    v-if="trial.job_id"
                    :to="`/plugins/training-core/jobs/${encodeURIComponent(trial.job_id)}`"
                    class="text-caption text-primary text-decoration-none"
                    data-test="trial-job-link"
                  >{{ t('training_core.hpo.detailPanel.openTrialJob', '查看任务') }}</router-link>
                </td>
                <td>
                  <v-chip size="x-small" :color="stateColor(trial.state)" variant="tonal">{{ stateLabel(trial.state) }}</v-chip>
                  <div v-if="trial.state === 'failed' || (trial.state === 'cancelled' && Boolean(trial.failure_code || trial.failure_type))" class="text-caption text-error text-wrap-anywhere">{{ trialFailure(trial) }}</div>
                </td>
                <td class="text-wrap-anywhere">{{ formatParams(trial.params) }}</td>
                <td>{{ formatObjective(trial.objective_value) }}</td>
                <td>{{ trial.rung ?? t('training_core.common.empty') }}</td>
              </tr>
            </tbody>
          </v-table>
          <div v-else class="hpo-detail__empty">{{ t('training_core.hpo.noTrials') }}</div>
          <div v-if="trials.length" class="hpo-detail__mobile-trials">
            <article v-for="trial in visibleTrials" :key="`mobile-${trial.id}`" class="hpo-detail__trial-card">
              <div class="d-flex align-center justify-space-between ga-2">
                <strong>{{ t('training_core.hpo.detailPanel.trialLabel', { no: trial.trial_no }) }}</strong>
                <v-chip size="x-small" :color="stateColor(trial.state)" variant="tonal">{{ stateLabel(trial.state) }}</v-chip>
              </div>
              <div class="hpo-detail__trial-card-meta">
                <span>{{ t('training_core.hpo.objectiveValue') }}: {{ formatObjective(trial.objective_value) }}</span>
                <span>{{ t('training_core.hpo.rung') }}: {{ trial.rung ?? t('training_core.common.empty') }}</span>
                <router-link
                  v-if="trial.job_id"
                  :to="`/plugins/training-core/jobs/${encodeURIComponent(trial.job_id)}`"
                  class="text-caption text-primary text-decoration-none"
                  data-test="trial-job-link"
                >{{ t('training_core.hpo.detailPanel.openTrialJob', '查看任务') }}</router-link>
              </div>
              <div v-if="trial.state === 'failed' || (trial.state === 'cancelled' && Boolean(trial.failure_code || trial.failure_type))" class="text-caption text-error text-wrap-anywhere">{{ trialFailure(trial) }}</div>
              <code>{{ formatParams(trial.params) }}</code>
            </article>
          </div>
          <div v-if="trials.length > trialPreviewLimit" class="hpo-detail__trial-more">
            <v-btn variant="text" color="primary" size="small" @click="showAllTrials = !showAllTrials">
              {{ showAllTrials ? t('training_core.hpo.detailPanel.hideAllTrials') : t('training_core.hpo.detailPanel.showAllTrials', { count: trials.length }) }}
            </v-btn>
          </div>
        </template>
      </section>

      <div class="hpo-detail__visual-grid">
      <section class="hpo-detail__section hpo-detail__trend">
        <div class="hpo-detail__section-heading">
          <div>
            <h3>{{ t('training_core.hpo.detailPanel.trendTitle', { value: study.objective_metric }) }}</h3>
            <span>{{ t('training_core.hpo.detailPanel.trendSubtitle') }}</span>
          </div>
        </div>
        <div v-if="trendPoints.length >= 2" class="hpo-detail__chart-wrap">
          <PluginChart :option="trendOption" height="180px" />
        </div>
        <div v-else class="hpo-detail__empty">{{ t('training_core.hpo.detailPanel.noTrendData') }}</div>
      </section>

      <section class="hpo-detail__section hpo-detail__distribution">
        <div class="hpo-detail__section-heading">
          <div>
            <h3>{{ t('training_core.hpo.detailPanel.distributionTitle') }}</h3>
            <span>{{ t('training_core.hpo.detailPanel.distributionSubtitle') }}</span>
          </div>
        </div>
        <div v-if="distributionTotal" class="hpo-detail__distribution-body">
          <PluginChart :option="distributionOption" height="140px" class="hpo-detail__donut" />
          <div class="hpo-detail__distribution-legend">
            <div v-for="segment in distributionSegments" :key="`legend-${segment.state}`" class="hpo-detail__legend-row">
              <span :class="['hpo-detail__legend-dot', `hpo-detail__legend-dot--${segment.state}`]" aria-hidden="true" />
              <span>{{ stateLabel(segment.state) }}</span>
              <strong>{{ segment.count }}</strong>
              <small>({{ segment.percent }}%)</small>
            </div>
          </div>
        </div>
        <div v-else class="hpo-detail__empty">{{ t('training_core.hpo.detailPanel.noDistributionData') }}</div>
      </section>

      <section v-if="parameterAxes.length > 1" class="hpo-detail__section hpo-detail__parallel">
        <div class="hpo-detail__section-heading">
          <div>
            <h3>{{ t('training_core.hpo.detailPanel.parameterDistributionTitle') }}</h3>
            <span>{{ t('training_core.hpo.detailPanel.parameterDistributionSubtitle') }}</span>
          </div>
        </div>
        <div class="hpo-detail__parallel-wrap">
          <PluginChart :option="parallelOption" height="210px" />
        </div>
      </section>
      </div>
    </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { PluginChart, PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatDateTime } from '../composables/useFormatting.ts'
import type { HpoSearchSpaceSpec, HpoStudy, HpoTrial } from '../types/hpo.ts'

const props = defineProps<{
  study: HpoStudy
  trials: HpoTrial[]
  loading: boolean
  trialsLoading: boolean
  error?: string
  actionError?: string
  trialsError?: string
  actionBusy: boolean
  actionsDisabled?: boolean
  canWrite: boolean
  mobile?: boolean
}>()

defineEmits<{
  (event: 'close'): void
  (event: 'start'): void
  (event: 'pause'): void
  (event: 'cancel'): void
  (event: 'retry'): void
  (event: 'retry-trials'): void
}>()

const { t } = useTrainingI18n()
const terminalStates = new Set(['completed', 'cancelled', 'failed', 'budget_exhausted'])
const trialPreviewLimit = 5
const failureCodes = new Set([
  'gpu_ambiguous', 'gpu_unavailable', 'project_missing', 'template_missing', 'prepare_failed',
  'dispatch_prepare_failed', 'dispatch_retry_exhausted', 'disk_quota_unavailable', 'disk_quota_conflict',
  'isolation_account_unavailable', 'budget', 'metric_missing', 'timeout',
  'infrastructure', 'runner', 'resource', 'user_code',
])
function trialFailure(trial: HpoTrial) {
  const code = [trial.failure_code, trial.failure_type].find(value => value && failureCodes.has(value))
  return t(`training_core.hpo.detailPanel.failures.${code || 'unknown'}`)
}

const showAllTrials = ref(false)
const isTerminal = computed(() => terminalStates.has(props.study.state))
const startConfigured = computed(() => typeof props.study.job_template.env_preset_version_id === 'string' && Boolean(props.study.job_template.env_preset_version_id))
const completedCount = computed(() => props.study.completed_trial_count ?? props.trials.filter(trial => ['completed', 'pruned', 'failed', 'cancelled'].includes(trial.state)).length)
const progressPercent = computed(() => Math.min(100, Math.round((completedCount.value / Math.max(props.study.max_trials, 1)) * 100)))
const activeTrial = computed(() => props.trials.find(trial => ['pending', 'submitted', 'running'].includes(trial.state)) || null)
const orderedTrials = computed(() => [...props.trials].sort((a, b) => b.trial_no - a.trial_no))
const visibleTrials = computed(() => showAllTrials.value ? orderedTrials.value : orderedTrials.value.slice(0, trialPreviewLimit))

const bestTrial = computed(() => {
  const candidates = props.trials.filter(trial => trial.state === 'completed' && numericObjective(trial.objective_value) !== null)
  if (!candidates.length) return null
  return candidates.reduce((best, candidate) => {
    const current = numericObjective(candidate.objective_value) as number
    const previous = numericObjective(best.objective_value) as number
    return props.study.direction === 'maximize' ? (current > previous ? candidate : best) : (current < previous ? candidate : best)
  })
})
const bestObjective = computed(() => bestTrial.value ? formatObjective(bestTrial.value.objective_value) : props.study.best_objective_value || t('training_core.hpo.detailPanel.none'))
const bestTrialLabel = computed(() => bestTrial.value
  ? t('training_core.hpo.detailPanel.trialLabel', { no: bestTrial.value.trial_no })
  : props.study.best_trial_no
    ? t('training_core.hpo.detailPanel.trialLabel', { no: props.study.best_trial_no })
    : t('training_core.hpo.detailPanel.noBestTrial'))

const searchSpaceRows = computed(() => Object.entries(props.study.search_space).map(([name, spec]) => ({
  name,
  type: t(`training_core.hpo.parameterTypes.${spec.type}`),
  values: searchSpaceValue(spec),
})))
const jobConfig = computed(() => {
  const entrypoint = typeof props.study.job_template.entrypoint === 'string' && props.study.job_template.entrypoint.trim()
    ? props.study.job_template.entrypoint
    : t('training_core.hpo.detailPanel.unset')
  const request = isRecord(props.study.job_template.gpu_request) ? props.study.job_template.gpu_request : null
  const count = request && typeof request.count === 'number' && Number.isFinite(request.count) ? String(request.count) : t('training_core.hpo.detailPanel.unset')
  return { entrypoint, gpuCount: count, environmentConfigured: typeof props.study.job_template.env_preset_version_id === 'string' && Boolean(props.study.job_template.env_preset_version_id) }
})
const trendPoints = computed(() => {
  const values = props.trials
    .map(trial => ({ label: String(trial.trial_no), value: numericObjective(trial.objective_value) }))
    .filter((item): item is { label: string; value: number } => item.value !== null)
    .sort((a, b) => Number(a.label) - Number(b.label))
  if (values.length < 2) return []
  return values
})

/**
 * 目标值趋势面积图 option。
 *
 * 按 trial 序号横轴展示目标值变化，末点保留数据点便于定位最优解。
 *
 * @returns ECharts option。
 */
const trendOption = computed(() => ({
  animation: false,
  aria: { enabled: true },
  grid: { top: 16, right: 16, bottom: 8, left: 8, containLabel: true },
  tooltip: {
    trigger: 'axis',
    confine: true,
    formatter: (params: Array<{ axisValueLabel?: string; value?: [number, number] }>) => {
      const items = Array.isArray(params) ? params : [params]
      if (items.length === 0) return ''
      return `${t('training_core.hpo.detailPanel.trialLabel', { no: items[0]?.axisValueLabel ?? '' })}<br/>${formatObjective(items[0]?.value?.[1] ?? 0)}`
    },
  },
  legend: { show: false },
  xAxis: {
    type: 'category',
    data: trendPoints.value.map(point => point.label),
    name: t('training_core.hpo.trialNo', 'Trial'),
    nameTextStyle: { fontSize: 10 },
    axisLabel: { fontSize: 10 },
    axisLine: { show: true },
    axisTick: { show: false },
  },
  yAxis: {
    type: 'value',
    scale: true,
    axisLabel: { fontSize: 10, formatter: (value: number) => formatObjective(value) },
    axisLine: { show: false },
    axisTick: { show: false },
    splitLine: { lineStyle: { color: 'rgba(128,128,128,0.16)' } },
  },
  series: [{
    type: 'line',
    name: props.study.objective_metric,
    smooth: true,
    showSymbol: true,
    symbolSize: 5,
    areaStyle: { opacity: 0.14 },
    data: trendPoints.value.map(point => point.value),
  }],
}))

interface DistributionSegment {
  state: string
  count: number
  percent: number
  offset: number
}

const distributionSegments = computed<DistributionSegment[]>(() => {
  const order = ['completed', 'running', 'paused', 'pending', 'submitted', 'failed', 'cancelled', 'pruned']
  const counts = new Map<string, number>()
  for (const trial of props.trials) counts.set(trial.state, (counts.get(trial.state) ?? 0) + 1)
  const total = props.trials.length
  let offset = 0
  return order
    .map(state => ({ state, count: counts.get(state) ?? 0 }))
    .filter(item => item.count > 0)
    .map(item => {
      const percent = Math.round((item.count / total) * 1000) / 10
      const segment = { ...item, percent, offset }
      offset += percent
      return segment
    })
})
const distributionTotal = computed(() => props.trials.length)

/** 各 trial 状态的固定配色，与图例保持一致。 */
const STATE_COLORS: Record<string, string> = {
  completed: '#2e7d32',
  running: '#1976d2',
  paused: '#f9a825',
  pending: '#78909c',
  submitted: '#5e35b1',
  failed: '#c62828',
  cancelled: '#ef6c00',
  pruned: '#8d6e63',
}

/**
 * trial 状态分布环形图 option。
 *
 * 中心显示 trial 总数；各状态颜色与右侧图例一致。
 *
 * @returns ECharts option。
 */
const distributionOption = computed(() => ({
  animation: false,
  aria: { enabled: true },
  tooltip: { trigger: 'item', confine: true, formatter: '{b}: {c} ({d}%)' },
  legend: { show: false },
  graphic: [
    {
      type: 'text',
      left: 'center',
      top: '42%',
      style: { text: String(distributionTotal.value), fontSize: 20, fontWeight: 700, textAlign: 'center' },
    },
    {
      type: 'text',
      left: 'center',
      top: '56%',
      style: { text: t('training_core.hpo.trials'), fontSize: 10, textAlign: 'center' },
    },
  ],
  series: [{
    type: 'pie',
    radius: ['56%', '78%'],
    center: ['50%', '50%'],
    padAngle: 1,
    itemStyle: { borderRadius: 3 },
    label: { show: false },
    labelLine: { show: false },
    data: distributionSegments.value.map(segment => ({
      name: stateLabel(segment.state),
      value: segment.count,
      itemStyle: { color: STATE_COLORS[segment.state] ?? '#78909c' },
    })),
  }],
}))

interface ParameterAxis {
  name: string
  type: string
  minLabel: string
  maxLabel: string
  spec: HpoSearchSpaceSpec
}

const parameterAxes = computed<ParameterAxis[]>(() => Object.entries(props.study.search_space).slice(0, 5).map(([name, spec]) => {
  const values = spec.vals?.map(formatParamValue) ?? []
  const minLabel = values[0] ?? (spec.minval === undefined ? t('training_core.hpo.detailPanel.unset') : formatParamValue(spec.minval))
  const maxLabel = values.length ? values[values.length - 1] : (spec.maxval === undefined ? t('training_core.hpo.detailPanel.unset') : formatParamValue(spec.maxval))
  return { name, type: spec.type, minLabel, maxLabel, spec }
}))

/**
 * 超参平行坐标图 option。
 *
 * 每条线是一个已完成 trial，横轴是各超参维度、纵轴归一化到 0-1；
 * 最优 trial 用高亮色和更粗线宽标出。
 *
 * @returns ECharts option。
 */
const parallelOption = computed(() => {
  const axes = parameterAxes.value
  const completed = props.trials.filter(trial => trial.state === 'completed')
  const bestId = bestTrial.value?.id

  const data = completed.slice(-40).map(trial => ({
    name: t('training_core.hpo.detailPanel.trialLabel', { no: trial.trial_no }),
    value: axes.map(axis => Number(parameterPosition(trial.params[axis.name], axis.spec).toFixed(4))),
    lineStyle: trial.id === bestId
      ? { width: 3, opacity: 1, color: '#2e7d32' }
      : { width: 1, opacity: 0.42 },
  }))

  return {
    animation: false,
    aria: { enabled: true },
    tooltip: { trigger: 'item', confine: true },
    legend: { show: false },
    parallelAxis: axes.map((axis, index) => ({
      dim: index,
      name: axis.name,
      nameLocation: 'start',
      nameTextStyle: { fontSize: 10 },
      axisLabel: { fontSize: 9, formatter: (value: number) => value.toFixed(2) },
      min: 0,
      max: 1,
    })),
    parallel: {
      left: 12,
      right: 24,
      top: 34,
      bottom: 12,
      parallelAxisDefault: {
        type: 'value',
        axisLine: { lineStyle: { color: 'rgba(128,128,128,0.4)' } },
        splitLine: { show: false },
      },
    },
    series: [{
      type: 'parallel',
      name: t('training_core.hpo.detailPanel.parameterDistributionTitle', '参数分布'),
      smooth: false,
      data,
    }],
  }
})

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function numericObjective(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null
  const parsed = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

function formatObjective(value: number | string | null | undefined): string {
  const numeric = numericObjective(value)
  return numeric === null ? (value === null || value === undefined || value === '' ? t('training_core.hpo.detailPanel.none') : String(value)) : numeric.toLocaleString(undefined, { maximumFractionDigits: 6 })
}

function formatParamValue(value: unknown): string {
  if (typeof value === 'number' && Number.isFinite(value)) {
    if (value === 0) return '0'
    const absolute = Math.abs(value)
    if (absolute < 0.001 || absolute >= 1000) return value.toExponential(2).replace(/\.?(\d*?)0+e/, '$1e')
    return value.toLocaleString(undefined, { maximumFractionDigits: 4 })
  }
  if (typeof value === 'string') {
    const trimmed = value.trim()
    if (/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(trimmed)) return formatParamValue(Number(trimmed))
    return value
  }
  const serialized = JSON.stringify(value)
  return serialized === undefined ? String(value) : serialized
}

function formatParams(params: Record<string, unknown>): string {
  return Object.entries(params).map(([key, value]) => `${key}=${formatParamValue(value)}`).join(' · ') || t('training_core.hpo.detailPanel.none')
}

function searchSpaceValue(spec: HpoSearchSpaceSpec): string {
  if (spec.type === 'const') return formatParamValue(spec.val)
  if (spec.vals?.length) return spec.vals.map(formatParamValue).join(', ')
  if (spec.minval !== undefined || spec.maxval !== undefined) {
    const empty = t('training_core.hpo.detailPanel.none')
    return `${spec.minval === undefined ? empty : formatParamValue(spec.minval)} – ${spec.maxval === undefined ? empty : formatParamValue(spec.maxval)}`
  }
  return t('training_core.hpo.detailPanel.unset')
}

function parameterPosition(value: unknown, spec: HpoSearchSpaceSpec): number {
  if (spec.vals?.length) {
    const index = spec.vals.findIndex(candidate => String(candidate) === String(value))
    return index < 0 ? 0.5 : index / Math.max(spec.vals.length - 1, 1)
  }
  const numeric = numericObjective(typeof value === 'number' || typeof value === 'string' ? value : null)
  if (numeric === null || spec.minval === undefined || spec.maxval === undefined || spec.maxval === spec.minval) return 0.5
  if (spec.type === 'log' && spec.minval > 0 && spec.maxval > 0 && numeric > 0) {
    const min = Math.log(spec.minval)
    const max = Math.log(spec.maxval)
    return Math.min(1, Math.max(0, (Math.log(numeric) - min) / (max - min)))
  }
  return Math.min(1, Math.max(0, (numeric - spec.minval) / (spec.maxval - spec.minval)))
}

function stateColor(state: string): string {
  if (state === 'running') return 'info'
  if (state === 'completed') return 'success'
  if (state === 'failed' || state === 'cancelled') return 'error'
  if (state === 'paused' || state === 'budget_exhausted') return 'warning'
  return 'default'
}

function stateLabel(state: string): string {
  return t(`training_core.hpo.states.${state}`, t('training_core.hpo.states.unknown'))
}

function strategyLabel(strategy: string): string {
  return t(`training_core.hpo.strategies.${strategy}`, t('training_core.hpo.strategies.unknown'))
}

function directionLabel(direction: string): string {
  return t(`training_core.hpo.directions.${direction}`, t('training_core.hpo.directions.unknown'))
}
</script>

<style scoped>
.hpo-detail {
  min-width: 0;
  container-type: inline-size;
  container-name: hpo-detail;
  color: rgb(var(--v-theme-on-surface));
}

.hpo-detail :deep(.v-btn) { text-transform: none !important; }

.hpo-detail__header-actions,
.hpo-detail__meta,
.hpo-detail__section-heading {
  display: flex;
  align-items: center;
}

.hpo-detail__header-actions {
  flex-wrap: wrap;
  justify-content: flex-start;
  gap: 8px;
  margin-top: 12px;
}

.hpo-detail__eyebrow,
.hpo-detail__meta,
.hpo-detail__section-heading > span,
.hpo-detail__summary-card > span,
.hpo-detail__summary-card > small,
.hpo-detail__trial-card-meta {
  color: rgba(var(--v-theme-on-surface), .62);
  font-size: 12px;
}

.hpo-detail__meta {
  flex-wrap: wrap;
  gap: 8px 14px;
}

.hpo-detail__summary-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}

.hpo-detail__summary-card,
.hpo-detail__section {
  min-width: 0;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
}

.hpo-detail__summary-card {
  display: flex;
  min-height: 98px;
  flex-direction: column;
  gap: 7px;
  padding: 14px;
}

.hpo-detail__summary-card strong {
  color: rgb(var(--v-theme-primary));
  font-size: 20px;
  line-height: 1.2;
}

.hpo-detail__summary-card small {
  overflow-wrap: anywhere;
}

.hpo-detail__two-column {
  display: grid;
  grid-template-columns: minmax(0, 1.05fr) minmax(0, .95fr);
  gap: 12px;
  margin-bottom: 12px;
}

.hpo-detail__section {
  overflow: hidden;
  margin-bottom: 12px;
}

.hpo-detail__section-heading {
  justify-content: space-between;
  gap: 12px;
  min-width: 0;
  padding: 14px 16px 11px;
  border-bottom: 1px solid rgba(var(--v-border-color), .14);
}

.hpo-detail__section-heading h3 {
  margin: 0;
  font-size: 15px;
}

.hpo-detail__search-space {
  padding: 8px 16px 12px;
}

.hpo-detail__search-row {
  display: grid;
  grid-template-columns: minmax(88px, .95fr) minmax(64px, .65fr) minmax(90px, 1.1fr);
  gap: 10px;
  align-items: center;
  min-height: 38px;
  border-bottom: 1px solid rgba(var(--v-border-color), .1);
  font-size: 13px;
}

.hpo-detail__search-row:last-child { border-bottom: 0; }
.hpo-detail__search-row--heading { color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
.hpo-detail__search-row > * { min-width: 0; overflow-wrap: anywhere; }

.hpo-detail__facts {
  margin: 0;
  padding: 8px 16px 12px;
}

.hpo-detail__facts > div {
  display: grid;
  grid-template-columns: 112px minmax(0, 1fr);
  gap: 10px;
  padding: 9px 0;
  border-bottom: 1px solid rgba(var(--v-border-color), .1);
  font-size: 13px;
}

.hpo-detail__facts > div:last-child { border-bottom: 0; }
.hpo-detail__facts dt { color: rgba(var(--v-theme-on-surface), .62); }
.hpo-detail__facts dd { min-width: 0; margin: 0; overflow-wrap: anywhere; }

.hpo-detail__trial-table { padding: 0 10px 10px; }
.hpo-detail__trial-table :deep(table) { table-layout: fixed; width: 100%; }
.hpo-detail__trial-table :deep(th),
.hpo-detail__trial-table :deep(td) { max-width: 240px; overflow-wrap: anywhere; }
.hpo-detail__trial-table :deep(th) { white-space: nowrap; }
.hpo-detail__trial-table :deep(th:nth-child(1)) { width: 64px; }
.hpo-detail__trial-table :deep(th:nth-child(2)) { width: 70px; }
.hpo-detail__trial-table :deep(th:nth-child(4)) { width: 70px; }
.hpo-detail__trial-table :deep(th:nth-child(5)) { width: 64px; }
.hpo-detail__trial-table :deep(td:nth-child(3)) { min-width: 0; white-space: normal; overflow-wrap: anywhere; }
.hpo-detail__trial-more { display: flex; justify-content: center; padding: 0 12px 10px; }

.hpo-detail__mobile-trials { display: none; }
.hpo-detail__trial-card { padding: 12px 14px; border-top: 1px solid rgba(var(--v-border-color), .1); }
.hpo-detail__trial-card code { display: block; margin-top: 8px; color: rgb(var(--v-theme-on-surface)); white-space: pre-wrap; overflow-wrap: anywhere; }
.hpo-detail__trial-card-meta { display: flex; flex-wrap: wrap; gap: 8px 14px; margin-top: 7px; }

.hpo-detail__loading,
.hpo-detail__empty {
  display: flex;
  min-height: 74px;
  align-items: center;
  justify-content: center;
  gap: 9px;
  padding: 16px;
  color: rgba(var(--v-theme-on-surface), .62);
  font-size: 13px;
  text-align: center;
}

.hpo-detail__chart-wrap { padding: 8px 8px 4px; }
.hpo-detail__results-grid { display: grid; grid-template-columns: minmax(0, 1.05fr) minmax(0, .95fr); gap: 12px; align-items: start; }
.hpo-detail__results-grid > .hpo-detail__section { margin-bottom: 0; }
.hpo-detail__visual-grid { display: grid; grid-template-columns: 1fr; gap: 12px; }
.hpo-detail__visual-grid > .hpo-detail__section { margin-bottom: 0; }
.hpo-detail__parallel { grid-column: auto; }
.hpo-detail__distribution-body { display: grid; grid-template-columns: minmax(112px, .9fr) minmax(130px, 1.1fr); align-items: center; gap: 10px; padding: 8px 12px 12px; }
.hpo-detail__donut { width: 100%; max-width: 150px; margin: 0 auto; }
.hpo-detail__legend-dot--completed { background: #2e7d32; }
.hpo-detail__legend-dot--running { background: #1976d2; }
.hpo-detail__legend-dot--paused { background: #f9a825; }
.hpo-detail__legend-dot--pending { background: #78909c; }
.hpo-detail__legend-dot--submitted { background: #5e35b1; }
.hpo-detail__legend-dot--failed { background: #c62828; }
.hpo-detail__legend-dot--cancelled { background: #ef6c00; }
.hpo-detail__legend-dot--pruned { background: #8d6e63; }
.hpo-detail__distribution-legend { display: grid; gap: 8px; min-width: 0; }
.hpo-detail__legend-row { display: grid; grid-template-columns: 8px minmax(0, 1fr) auto auto; gap: 6px; align-items: baseline; min-width: 0; font-size: 12px; }
.hpo-detail__legend-row > span:nth-child(2) { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hpo-detail__legend-row small { color: rgba(var(--v-theme-on-surface), .62); }
.hpo-detail__legend-dot { width: 8px; height: 8px; border-radius: 50%; }
.hpo-detail__parallel-wrap { padding: 8px 8px 4px; }
.text-wrap-anywhere { overflow-wrap: anywhere; }

@container hpo-detail (max-width: 959px) {
  .hpo-detail__header-actions { width: 100%; justify-content: flex-start; flex-wrap: wrap; }
  .hpo-detail__header-actions .v-btn:not(.v-btn--icon) { flex: 1 1 0; min-width: 0; }
  .hpo-detail__summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hpo-detail__two-column { grid-template-columns: 1fr; }
  .hpo-detail__results-grid { grid-template-columns: 1fr; }
  .hpo-detail__visual-grid { grid-template-columns: 1fr; }
  .hpo-detail__parallel { grid-column: auto; }
}

@container hpo-detail (max-width: 599px) {
  .hpo-detail__summary-grid { grid-template-columns: 1fr; }
  .hpo-detail__section-heading { align-items: flex-start; }
  .hpo-detail__search-row { grid-template-columns: 1fr 1fr; gap: 5px 10px; padding: 7px 0; }
  .hpo-detail__search-row > :last-child { grid-column: 1 / -1; }
  .hpo-detail__search-row--heading { display: none; }
  .hpo-detail__trial-table { display: none; }
  .hpo-detail__mobile-trials { display: block; }
}
</style>
