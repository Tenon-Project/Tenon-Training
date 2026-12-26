<template>
  <section v-if="!hideWhenEmpty || error || chartItems.length" class="job-metric-panel" data-test="job-metric-panel">
    <div v-if="loading && !chartItems.length" class="job-metric-panel__empty" role="status">
      <v-progress-linear indeterminate color="primary" class="job-metric-panel__progress" />
      <span>{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>
    <template v-else-if="error && !chartItems.length">
      <div class="job-metric-panel__header mb-3">
        <span class="text-subtitle-2">{{ t('training_core.jobDetail.metrics.jobCurves', '任务采集曲线') }}</span>
        <v-btn
          variant="text"
          size="small"
          icon="mdi-refresh"
          :loading="loading"
          :aria-label="t('training_core.common.actions.retry', '重试')"
          @click="reload"
        />
      </div>
      <v-alert type="warning" variant="tonal" density="compact" role="alert">
        {{ t('training_core.jobDetail.metrics.loadFailed', '训练曲线加载失败，请重试') }}
      </v-alert>
    </template>
    <template v-else-if="chartItems.length">
      <v-alert v-if="error" type="warning" variant="tonal" density="compact" role="alert" class="mb-3">
        <span>{{ t('training_core.jobDetail.metrics.loadFailed', '训练曲线加载失败，请重试') }}</span>
        <template #append>
          <v-btn variant="text" size="small" @click="reload">
            {{ t('training_core.common.actions.retry', '重试') }}
          </v-btn>
        </template>
      </v-alert>
      <MetricChartGrid
        v-model:smooth="smooth"
        :charts="chartItems"
        data-test="job-metric-grid"
      >
        <template #toolbar-start>
          <span class="text-subtitle-2 job-metric-panel__title">
            {{ t('training_core.jobDetail.metrics.jobCurves', '任务采集曲线') }}
          </span>
        </template>
        <template #toolbar-end>
          <v-btn
            variant="text"
            size="small"
            icon="mdi-refresh"
            :loading="loading"
            :aria-label="t('training_core.common.actions.refresh', '刷新')"
            @click="reload"
          />
        </template>
      </MetricChartGrid>
      <p v-if="truncated" class="text-caption text-medium-emphasis mt-2 mb-0">
        {{ t('training_core.jobDetail.metrics.truncated', '仅显示最新采集点；更早的记录未包含在当前结果中。') }}
      </p>
    </template>
    <div v-else class="job-metric-panel__empty" data-test="job-metrics-empty">
      <v-icon icon="mdi-chart-line-variant" size="34" class="job-metric-panel__empty-icon" />
      <span>{{ t('training_core.jobDetail.metrics.empty', '暂无训练曲线。任务采集到的训练指标将在此展示。') }}</span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, toRef, watch } from 'vue'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useJobTelemetryStream } from '../composables/useJobTelemetryStream.ts'
import { trainingApiErrorStatus, useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import MetricChartGrid, { type MetricChartItem, type MetricCoverage } from './MetricChartGrid.vue'

interface JobMetricSample {
  name: string
  step: number
  value: number
}

const props = defineProps<{ jobId: string; finished: boolean; hideWhenEmpty?: boolean; paused?: boolean }>()
const emit = defineEmits<{ 'metrics-loaded': [coverage: MetricCoverage] }>()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const error = ref(false)
const smooth = ref(false)
const truncated = ref(false)
const samples = ref<JobMetricSample[]>([])
const BASE_POLL_MS = 10000
const MAX_POLL_MS = 60000
let request: AbortController | null = null
let timer: ReturnType<typeof setTimeout> | null = null
let consecutiveErrors = 0

const jobIdRef = toRef(props, 'jobId')
const streamActive = computed(() => !props.finished && !props.paused)
const telemetryStream = useJobTelemetryStream(jobIdRef, streamActive, ['job_metric'], () => {
  void reload()
})

function clearTimer(): void {
  if (timer !== null) clearTimeout(timer)
  timer = null
}

function scheduleNextPoll(): void {
  clearTimer()
  if (props.finished || props.paused || telemetryStream.status.value === 'open') return
  if (typeof document !== 'undefined' && document.hidden) return
  const delay = Math.min(BASE_POLL_MS * (2 ** consecutiveErrors), MAX_POLL_MS)
  timer = setTimeout(() => void reload(), delay)
}

watch(telemetryStream.status, nextStatus => {
  if (nextStatus === 'open') clearTimer()
  else if (!props.finished && !props.paused && request === null && timer === null) scheduleNextPoll()
})

function onVisibilityChange(): void {
  if (typeof document !== 'undefined' && document.hidden) {
    clearTimer()
  }
}

function cancel(): void {
  request?.abort()
  request = null
  clearTimer()
}

function parseSamples(response: unknown): JobMetricSample[] {
  if (!response || typeof response !== 'object' || !Array.isArray((response as Record<string, unknown>).list)) {
    throw new Error('Job metric response unavailable')
  }
  return ((response as { list: unknown[] }).list).map(raw => {
    if (!raw || typeof raw !== 'object') throw new Error('Invalid metric')
    const row = raw as Record<string, unknown>
    if (
      typeof row.name !== 'string' ||
      !row.name.trim() ||
      typeof row.step !== 'number' ||
      !Number.isSafeInteger(row.step) ||
      row.step < 0 ||
      (typeof row.value !== 'number' && (typeof row.value !== 'string' || !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(row.value))) ||
      !Number.isFinite(Number(row.value))
    ) {
      throw new Error('Invalid metric sample')
    }
    return { name: row.name, step: row.step, value: Number(row.value) }
  })
}

async function reload(): Promise<void> {
  cancel()
  const id = props.jobId
  if (!id) {
    loading.value = false
    return
  }
  const controller = new AbortController()
  request = controller
  loading.value = true
  error.value = false
  const current = () => request === controller && !controller.signal.aborted && props.jobId === id
  try {
    const response = await apiCall(
      client => client.get(trainingEndpoints.jobs.metrics(id), { signal: controller.signal }),
      { silent: true },
    )
    if (!current()) return
    samples.value = parseSamples(response)
    truncated.value = (response as Record<string, unknown>).truncated === true
    consecutiveErrors = 0
  } catch (cause) {
    if (current()) {
      if ([401, 403, 404].includes(trainingApiErrorStatus(cause) ?? 0)) {
        samples.value = []
        truncated.value = false
      }
      error.value = true
      consecutiveErrors = Math.min(consecutiveErrors + 1, 4)
      if (samples.value.length === 0) truncated.value = false
    }
  } finally {
    if (current()) {
      loading.value = false
      request = null
      scheduleNextPoll()
    }
  }
}

const chartItems = computed<MetricChartItem[]>(() => {
  const grouped = new Map<string, Array<[number, number]>>()
  for (const item of samples.value) {
    const bucket = grouped.get(item.name) ?? []
    bucket.push([item.step, item.value])
    grouped.set(item.name, bucket)
  }
  return [...grouped.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([name, rawPoints]) => {
      const points = rawPoints.sort((a, b) => a[0] - b[0])
      const last = points[points.length - 1]
      return {
        name,
        series: [
          {
            key: name,
            label: name,
            points,
            lastValue: last ? last[1] : null,
            lastStep: last ? last[0] : null,
          },
        ],
      }
    })
})

watch(
  [chartItems, truncated, error],
  ([items, limited, failed]) => emit('metrics-loaded', {
    complete: !limited && !failed,
    entries: items.flatMap(item => item.series.map(series => ({name: item.name, source: 'runner', points: series.points}))),
  }),
  { immediate: true },
)

watch(() => props.paused, (paused, prev) => {
  if (paused) {
    clearTimer()
  } else if (prev && !props.finished && request === null) {
    void reload()
  }
})

watch(() => props.jobId, () => {
  samples.value = []
  truncated.value = false
  consecutiveErrors = 0
  void reload()
})
watch(() => props.finished, () => {
  if (!props.paused) void reload()
})
onMounted(() => {
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange)
  void reload()
})
onBeforeUnmount(() => {
  if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
  cancel()
})
</script>

<style scoped>
.job-metric-panel {
  min-inline-size: 0;
}

.job-metric-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.job-metric-panel__title {
  margin-inline-end: 4px;
}

.job-metric-panel__empty {
  min-block-size: 200px;
  padding: 20px 12px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.875rem;
  text-align: center;
}

.job-metric-panel__empty-icon {
  color: rgba(var(--v-theme-on-surface), 0.36);
}

.job-metric-panel__progress {
  max-inline-size: 200px;
}
</style>
