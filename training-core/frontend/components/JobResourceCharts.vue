<template>
  <div class="job-resource-charts">
    <div class="job-resource-charts__toolbar">
      <v-btn-toggle
        :model-value="range"
        class="job-resource-charts__range"
        density="compact"
        variant="outlined"
        color="primary"
        rounded="lg"
        divided
        mandatory
        @update:model-value="onRangeChange"
      >
        <v-btn
          v-for="option in rangeOptions"
          :key="option.value"
          :value="option.value"
          rounded="0"
          size="small"
          class="job-resource-charts__range-btn"
        >
          {{ option.label }}
        </v-btn>
      </v-btn-toggle>
      <v-select
        :model-value="interval"
        :items="intervalOptions"
        item-title="label"
        item-value="value"
        density="compact"
        variant="outlined"
        hide-details
        class="job-resource-charts__interval"
        :label="t('training_core.jobDetail.resourceCharts.interval', '采样粒度')"
        @update:model-value="onIntervalChange"
      />
      <v-spacer />
      <v-btn
        class="job-resource-charts__refresh"
        color="default"
        variant="tonal"
        rounded="lg"
        size="small"
        prepend-icon="mdi-refresh"
        :loading="loading"
        @click="reload"
      >
        {{ t('training_core.jobDetail.resourceCharts.refresh', '刷新') }}
      </v-btn>
    </div>

    <v-alert
      v-if="isDegraded"
      type="info"
      variant="tonal"
      density="compact"
      rounded="lg"
      class="mb-1"
    >
      {{ degradedMessage }}
    </v-alert>

    <v-card v-if="loading && !hasData" variant="outlined" class="job-resource-charts__card">
      <v-skeleton-loader type="card-avatar, article" />
    </v-card>

    <v-card v-else-if="loadError" variant="outlined" class="job-resource-charts__state-card job-resource-charts__state-card--error">
      <div class="job-resource-charts__state-body">
        <div class="job-resource-charts__state-icon job-resource-charts__state-icon--error">
          <v-icon icon="mdi-alert-circle-outline" size="22" />
        </div>
        <span class="job-resource-charts__state-text">{{ t('training_core.jobDetail.resourceCharts.errors.loadFailed', '无法加载资源曲线，请重试') }}</span>
        <v-btn color="error" variant="tonal" rounded="lg" size="small" prepend-icon="mdi-refresh" @click="reload">
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-card>

    <v-card v-else-if="!hasData" variant="outlined" class="job-resource-charts__state-card">
      <div class="job-resource-charts__state-body">
        <div class="job-resource-charts__state-icon">
          <v-icon icon="mdi-chart-areaspline" size="22" />
        </div>
        <span class="job-resource-charts__state-text">{{ emptyMessage }}</span>
        <v-btn color="default" variant="tonal" rounded="lg" size="small" prepend-icon="mdi-refresh" @click="reload">
          {{ t('training_core.jobDetail.resourceCharts.refresh', '刷新') }}
        </v-btn>
      </div>
    </v-card>

    <template v-else>
      <v-card
        v-if="taskPoints.length"
        variant="outlined"
        class="job-resource-charts__card"
      >
        <v-card-title class="job-resource-charts__title">
          <span class="job-resource-charts__title-group">
            <v-icon icon="mdi-application-brackets-outline" size="18" class="job-resource-charts__title-icon" />
            <span>{{ t('training_core.jobDetail.resourceCharts.task.title', '任务资源占用') }}</span>
          </span>
          <v-chip size="x-small" variant="tonal" color="grey">{{ precisionLabel(precision.task) }}</v-chip>
        </v-card-title>
        <v-divider />
        <v-card-text class="job-resource-charts__body">
          <ResourceLineChart
            :series="taskCharts"
            :y-max="100"
            :y-suffix="'%'"
            :empty-text="t('training_core.jobDetail.resourceCharts.task.empty', '任务运行后出现容器/进程级采样')"
          />
        </v-card-text>
      </v-card>

      <v-card
        v-if="nodePoints.length"
        variant="outlined"
        class="job-resource-charts__card"
      >
        <v-card-title class="job-resource-charts__title">
          <span class="job-resource-charts__title-group">
            <v-icon icon="mdi-server-outline" size="18" class="job-resource-charts__title-icon" />
            <span>{{ t('training_core.jobDetail.resourceCharts.node.title', '节点资源占用') }}</span>
          </span>
          <v-chip size="x-small" variant="tonal" color="grey">{{ precisionLabel(precision.node) }}</v-chip>
        </v-card-title>
        <v-divider />
        <v-card-text class="job-resource-charts__body">
          <div class="job-resource-charts__hint">
            <v-icon icon="mdi-information-outline" size="15" />
            <span>{{ t('training_core.jobDetail.resourceCharts.node.hint', '节点级采样粒度受系统设置中的存储间隔限制') }}</span>
          </div>
          <div class="job-resource-charts__chart-stack">
            <ResourceLineChart
              :series="nodeCpuChart"
              :y-max="100"
              :y-suffix="'%'"
              :empty-text="t('training_core.jobDetail.resourceCharts.node.empty', '暂无节点资源采样')"
            />
            <ResourceLineChart :series="nodeMemoryChart" />
          </div>
        </v-card-text>
      </v-card>

      <v-card
        v-if="acceleratorGroups.length"
        variant="outlined"
        class="job-resource-charts__card"
      >
        <v-card-title class="job-resource-charts__title">
          <span class="job-resource-charts__title-group">
            <v-icon icon="mdi-expansion-card" size="18" class="job-resource-charts__title-icon" />
            <span>{{ t('training_core.jobDetail.resourceCharts.accelerator.title', '加速器占用') }}</span>
          </span>
          <v-chip size="x-small" variant="tonal" color="grey">{{ precisionLabel(precision.accelerator) }}</v-chip>
        </v-card-title>
        <v-divider />
        <v-card-text class="job-resource-charts__body">
          <div
            v-for="group in acceleratorGroups"
            :key="group.acceleratorId"
            class="job-resource-charts__accelerator"
          >
            <div class="job-resource-charts__accelerator-label">{{ group.label }}</div>
            <ResourceLineChart
              :series="group.charts"
              :y-max="100"
              :y-suffix="'%'"
              :empty-text="t('training_core.jobDetail.resourceCharts.accelerator.empty', '暂无加速器采样')"
            />
          </div>
        </v-card-text>
      </v-card>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, toRef, watch } from 'vue'

import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import {
  useJobResourceSeries,
  type JobAcceleratorPoint,
  type JobResourcePoint,
  type JobResourcePrecision,
  type ResourceRangeKey,
} from '../composables/useJobResourceSeries.ts'
import ResourceLineChart, { type ResourceChartSeries } from './ResourceLineChart.vue'

interface Props {
  jobId: string
  /** 任务是否处于活跃态；决定加载后是否继续轮询。 */
  active?: boolean
  /** 后端返回的任务状态，用于活跃态兜底判断。 */
  jobState?: string
  /** CPU-only 任务没有加速器采样，空态文案不能暗示「未在受管节点运行」。 */
  cpuOnly?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  active: false,
  jobState: '',
  cpuOnly: false,
})

const { t } = useTrainingI18n()

const ACTIVE_STATES = ['allocating', 'dispatching', 'running']

const jobIdRef = toRef(props, 'jobId')
const activeRef = computed(() => props.active || ACTIVE_STATES.includes(props.jobState))

const { series, loading, loadError, range, interval, hasData, isDegraded, reload } =
  useJobResourceSeries(jobIdRef, activeRef)

const rangeOptions = computed<Array<{ value: ResourceRangeKey; label: string }>>(() => [
  { value: '1h', label: t('training_core.jobDetail.resourceCharts.ranges.1h', '近 1 小时') },
  { value: '6h', label: t('training_core.jobDetail.resourceCharts.ranges.6h', '近 6 小时') },
  { value: '24h', label: t('training_core.jobDetail.resourceCharts.ranges.24h', '近 24 小时') },
  { value: 'all', label: t('training_core.jobDetail.resourceCharts.ranges.all', '全部') },
])

const intervalOptions = computed<Array<{ value: '1m' | '5m'; label: string }>>(() => [
  { value: '1m', label: t('training_core.jobDetail.resourceCharts.intervals.1m', '1 分钟') },
  { value: '5m', label: t('training_core.jobDetail.resourceCharts.intervals.5m', '5 分钟') },
])

const precision = computed<JobResourcePrecision>(() => series.value.precision)

const nodePoints = computed(() => series.value.node_series)
const taskPoints = computed(() => series.value.task_series)
const acceleratorPoints = computed(() => series.value.accelerator_series)

const emptyMessage = computed(() => {
  if (activeRef.value) {
    return t(
      'training_core.jobDetail.resourceCharts.emptyRunning',
      '任务运行中，正在等待第一批资源采样',
    )
  }
  if (props.cpuOnly) {
    return t(
      'training_core.jobDetail.resourceCharts.emptyCpu',
      '该 CPU 任务暂无资源采样，请确认任务已分配到节点且采样未过保留期',
    )
  }
  return t(
    'training_core.jobDetail.resourceCharts.empty',
    '该任务没有可用的资源采样，可能未在受管节点上运行或采样数据已过保留期',
  )
})

const degradedMessage = computed(() => {
  const names = series.value.degraded
    .map(segment => t(`training_core.jobDetail.resourceCharts.degraded.${segment}`, segmentName(segment)))
    .join('、')
  return t(
    'training_core.jobDetail.resourceCharts.degradedHint',
    '部分曲线暂时不可用：{segments}',
    { segments: names },
  )
})

const nodeCpuChart = computed<ResourceChartSeries[]>(() => buildPercentCharts(
  nodePoints.value,
  [
    {
      key: 'cpu_usage',
      label: t('training_core.jobDetail.resourceCharts.node.cpu', 'CPU 使用率'),
    },
  ],
))

/**
 * 节点内存曲线：有总量时画百分比，否则退化到绝对字节。
 *
 * 节点详情契约不保证返回内存总量，此时用百分比会失真，因此按 GiB
 * 展示实际占用，Y 轴自适应。
 */
const nodeMemoryChart = computed<ResourceChartSeries[]>(() => {
  const hasRatio = nodePoints.value.some(point => point.memory_usage !== null)
  const label = t('training_core.jobDetail.resourceCharts.node.memory', '内存使用')
  const unit = hasRatio ? '%' : 'GiB'
  const points = hasRatio
    ? nodePoints.value
      .map(point => ({ ts: point.ts, value: point.memory_usage }))
    : nodePoints.value
      .map(point => ({
        ts: point.ts,
        value: point.memory_used === null ? null : point.memory_used / (1024 ** 3),
      }))
  return [{
    label,
    unit,
    points: points.filter(
      (item): item is { ts: number; value: number } => item.value !== null,
    ),
  }]
})

const taskCharts = computed<ResourceChartSeries[]>(() => buildPercentCharts(
  taskPoints.value,
  [
    {
      key: 'cpu_usage',
      label: t('training_core.jobDetail.resourceCharts.task.cpu', 'CPU 使用率'),
    },
    {
      key: 'memory_usage',
      label: t('training_core.jobDetail.resourceCharts.task.memory', '内存使用率'),
    },
  ],
))

const acceleratorGroups = computed(() => {
  const grouped = new Map<string, JobAcceleratorPoint[]>()
  for (const point of acceleratorPoints.value) {
    const list = grouped.get(point.accelerator_id) || []
    list.push(point)
    grouped.set(point.accelerator_id, list)
  }
  return [...grouped.entries()].map(([acceleratorId, points]) => ({
    acceleratorId,
    label: points[0]?.label || acceleratorId,
    charts: buildPercentCharts(points, [
      {
        key: 'gpu_util',
        label: t('training_core.jobDetail.resourceCharts.accelerator.utilization', '利用率'),
      },
      {
        key: 'memory_usage',
        label: t('training_core.jobDetail.resourceCharts.accelerator.memory', '显存使用率'),
      },
    ]),
  }))
})

/** 把采样点按指标拆成图表序列，缺失值跳过而不是补零。 */
function buildPercentCharts(
  points: Array<JobResourcePoint | JobAcceleratorPoint>,
  definitions: Array<{ key: string; label: string }>,
): ResourceChartSeries[] {
  return definitions.map(definition => ({
    label: definition.label,
    points: points
      .map(point => ({
        ts: point.ts,
        value: readNumericField(point, definition.key),
      }))
      .filter((item): item is { ts: number; value: number } => item.value !== null),
  }))
}

/** 读取数值字段，容忍 null 与非法值。 */
function readNumericField(source: object, key: string): number | null {
  const raw = (source as Record<string, unknown>)[key]
  if (raw === null || raw === undefined) return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
}

/** 归因粒度文案。 */
function precisionLabel(value: string): string {
  if (value === 'process') return t('training_core.jobDetail.resourceCharts.precision.process', '进程级归因')
  if (value === 'container') return t('training_core.jobDetail.resourceCharts.precision.container', '容器级归因')
  if (value === 'node') return t('training_core.jobDetail.resourceCharts.precision.node', '节点整机')
  return t('training_core.jobDetail.resourceCharts.precision.none', '暂无数据')
}

/** 降级段名的兜底可读文案。 */
function segmentName(segment: string): string {
  if (segment === 'node_series') return t('training_core.jobDetail.resourceCharts.node.title', '节点资源占用')
  if (segment === 'accelerator_series') return t('training_core.jobDetail.resourceCharts.accelerator.title', '加速器占用')
  return t('training_core.jobDetail.resourceCharts.task.title', '任务资源占用')
}

function onRangeChange(value: unknown): void {
  if (value === '1h' || value === '6h' || value === '24h' || value === 'all') {
    range.value = value
    reload()
  }
}

function onIntervalChange(value: unknown): void {
  if (value === '1m' || value === '5m') {
    interval.value = value
    reload()
  }
}

onMounted(reload)

watch(
  () => props.jobId,
  () => reload(),
)
</script>

<style scoped>
.job-resource-charts {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.job-resource-charts__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.job-resource-charts__range {
  height: 34px;
  border-color: rgba(var(--v-border-color), 0.24) !important;
}

.job-resource-charts__range-btn {
  height: 32px !important;
  min-width: 56px;
  font-size: 0.75rem;
  font-weight: 500;
  text-transform: none;
  letter-spacing: 0;
}

.job-resource-charts__interval {
  max-width: 156px;
  min-width: 132px;
}

.job-resource-charts__refresh {
  height: 32px !important;
  font-weight: 500;
  text-transform: none;
  letter-spacing: 0;
}

.job-resource-charts__card,
.job-resource-charts__state-card {
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18)) !important;
  border-radius: var(--sm-radius, 8px) !important;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.job-resource-charts__state-card {
  padding: 28px 20px;
}

.job-resource-charts__state-card--error {
  border-color: rgba(var(--v-theme-error), 0.28) !important;
}

.job-resource-charts__state-body {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  text-align: center;
}

.job-resource-charts__state-icon {
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 50%;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.job-resource-charts__state-icon--error {
  background: rgba(var(--v-theme-error), 0.12);
  color: rgb(var(--v-theme-error));
}

.job-resource-charts__state-text {
  font-size: 0.875rem;
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.job-resource-charts__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 16px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  font-size: 0.9375rem;
  font-weight: 600;
}

.job-resource-charts__title-group {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.job-resource-charts__title-icon {
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.job-resource-charts__body {
  padding: 14px 16px;
}

.job-resource-charts__hint {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 12px;
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.job-resource-charts__chart-stack {
  display: grid;
  gap: 16px;
}

.job-resource-charts__accelerator + .job-resource-charts__accelerator {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
}

.job-resource-charts__accelerator-label {
  font-size: 0.8125rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.82);
  margin-bottom: 8px;
}
</style>