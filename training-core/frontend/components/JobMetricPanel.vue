<template>
  <section v-if="!hideWhenEmpty || loading || error || metricNames.length" class="job-metric-panel" data-test="job-metric-panel">
    <div v-if="metricNames.length || error" class="job-metric-panel__toolbar mb-3">
      <span class="text-subtitle-2">{{ t('training_core.jobDetail.metrics.jobCurves', '任务采集曲线') }}</span>
      <v-select v-if="metricNames.length" v-model="selectedName" :items="metricNames" density="compact"
        variant="outlined" hide-details :label="t('training_core.runMetrics.metric', '指标')"
        class="job-metric-panel__select" data-test="job-metric-select" />
      <v-btn variant="text" size="small" icon="mdi-refresh" :loading="loading"
        :aria-label="t('training_core.common.actions.retry', '重试')" @click="reload" />
    </div>
    <div v-if="loading && !metricNames.length" class="job-metric-panel__empty" role="status">
      <v-progress-linear indeterminate color="primary" class="job-metric-panel__progress" />
      <span>{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>
    <v-alert v-else-if="error" type="warning" variant="tonal" density="compact" role="alert">
      {{ t('training_core.jobDetail.metrics.loadFailed', '训练曲线加载失败，请重试') }}
    </v-alert>
    <template v-else-if="metricNames.length">
      <PluginChart :option="option" height="240px" data-test="job-metric-chart" />
      <p v-if="truncated" class="text-caption text-medium-emphasis">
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
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { PluginChart } from '@tenon/plugin-ui'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{ jobId: string; finished: boolean; hideWhenEmpty?: boolean }>()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()
const loading = ref(false), error = ref(false), selectedName = ref(''), truncated = ref(false)
const samples = ref<Array<{ name: string; step: number; value: number }>>([])
const metricNames = computed(() => [...new Set(samples.value.map(item => item.name))].sort())
let request: AbortController | null = null
let timer: ReturnType<typeof setTimeout> | null = null

function cancel(): void {
  request?.abort(); request = null
  if (timer !== null) clearTimeout(timer)
  timer = null
}

function parseSamples(response: unknown): Array<{ name: string; step: number; value: number }> {
  if (!response || typeof response !== 'object' || !Array.isArray((response as Record<string, unknown>).list)) {
    throw new Error('Job metric response unavailable')
  }
  return ((response as { list: unknown[] }).list).map(raw => {
    if (!raw || typeof raw !== 'object') throw new Error('Invalid metric')
    const row = raw as Record<string, unknown>
    if (typeof row.name !== 'string' || !row.name.trim() || typeof row.step !== 'number' || !Number.isFinite(row.step)
      || row.step < 0 || (typeof row.value !== 'number' && (typeof row.value !== 'string' || !row.value.trim()))
      || !Number.isFinite(Number(row.value))) throw new Error('Invalid metric sample')
    return { name: row.name, step: row.step, value: Number(row.value) }
  })
}

async function reload(): Promise<void> {
  cancel()
  const id = props.jobId
  if (!id) return
  const controller = new AbortController()
  request = controller; loading.value = true; error.value = false
  const current = () => request === controller && !controller.signal.aborted && props.jobId === id
  try {
    const response = await apiCall(client => client.get(trainingEndpoints.jobs.metrics(id), { signal: controller.signal }), { silent: true })
    if (!current()) return
    samples.value = parseSamples(response)
    truncated.value = (response as Record<string, unknown>).truncated === true
    if (!metricNames.value.includes(selectedName.value)) selectedName.value = metricNames.value[0] || ''
  } catch {
    if (current()) { error.value = true; samples.value = []; truncated.value = false }
  } finally {
    if (current()) {
      loading.value = false; request = null
      if (!props.finished) timer = setTimeout(() => void reload(), 10000)
    }
  }
}

const option = computed(() => {
  const points = samples.value.filter(item => item.name === selectedName.value)
    .sort((a, b) => a.step - b.step).map(item => [item.step, item.value])
  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 16, right: 40, bottom: 16, left: 8, containLabel: true },
    tooltip: { trigger: 'axis', confine: true, renderMode: 'richText' },
    xAxis: { type: 'value', name: 'step', min: 'dataMin' },
    yAxis: { type: 'value', scale: true },
    series: [{ type: 'line', name: selectedName.value, showSymbol: points.length < 2, data: points }],
  }
})

watch(() => props.jobId, () => { samples.value = []; selectedName.value = ''; truncated.value = false; void reload() })
watch(() => props.finished, () => void reload())
onMounted(() => void reload())
onBeforeUnmount(cancel)
</script>

<style scoped>
.job-metric-panel { min-width: 0; }
.job-metric-panel__toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; }
.job-metric-panel__select { flex: 1 1 160px; max-width: 320px; }
.job-metric-panel__empty { min-height: 200px; padding: 20px 12px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; color: rgba(var(--v-theme-on-surface), 0.62); font-size: 0.875rem; text-align: center; }
.job-metric-panel__empty-icon { color: rgba(var(--v-theme-on-surface), 0.36); }
.job-metric-panel__progress { max-width: 200px; }
</style>
