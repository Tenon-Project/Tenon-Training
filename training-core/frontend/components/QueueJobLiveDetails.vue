<template>
  <section v-if="visible" class="queue-job-live-details" data-test="queue-job-live-details" :key="canonicalId">
    <section class="queue-job-live-details__section">
      <h3>{{ t('training_core.jobDetail.tabs.logs', '日志') }}</h3>
      <LogTail :key="`${canonicalId}-logs`" :job-id="canonicalId" :finished="finished" />
    </section>
    <section class="queue-job-live-details__section">
      <h3>{{ t('training_core.jobDetail.resourceCharts.task.title', '任务资源占用') }}</h3>
      <JobResourceCharts :key="`${canonicalId}-resources`" :job-id="canonicalId" :job-state="resourceState" :cpu-only="cpuOnly" />
    </section>
  </section>
</template>

<script setup lang="ts">
import { computed, inject, onBeforeUnmount, provide, ref, watch } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import {
  trainingApiErrorStatus, unwrapTrainingApiPayload, useTrainingApi,
  type TrainingHttpClient, type TrainingRequestConfig,
} from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import JobResourceCharts from './JobResourceCharts.vue'
import LogTail from './LogTail.vue'

const props = withDefaults(defineProps<{
  jobId: string
  jobState?: string | null
  executionPhase?: string | null
  computeReleased?: boolean
  cpuOnly?: boolean
  /** Must be supplied by the queue's trusted per-job capability + admin check. */
  authorized: boolean
  /** Only the open, currently selected detail may keep child subscriptions. */
  active?: boolean
}>(), { jobState: '', executionPhase: '', computeReleased: false, cpuOnly: false, active: true })
const emit = defineEmits<{ 'access-denied': [] }>()
const { t } = useTrainingI18n()
const { hasPermission } = useTrainingApi()
const client = inject<TrainingHttpClient | null>('httpClient', null)
const denied = ref(false)
const canonicalId = computed(() => {
  const id = props.jobId.toLowerCase()
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id) ? id : ''
})
// History and ticket requests must independently pass the trusted queue scope,
// plugin permissions and actual backend project ACL.
const permitted = () => props.authorized === true && props.active === true && Boolean(canonicalId.value) &&
  hasPermission('plugin.training-core.job.read') && hasPermission('plugin.training-core.training.scheduler.admin')
const visible = computed(() => Boolean(client) && permitted() && !denied.value)
const finished = computed(() => [props.jobState, props.executionPhase].some(state =>
  typeof state === 'string' && ['completed', 'failed', 'cancelled', 'preempted'].includes(state)))
const resourceState = computed(() => {
  if (finished.value) return props.jobState || props.executionPhase || 'completed'
  if (props.computeReleased) return 'finalizing'
  const phase = ({ queued: 'queued', scheduling: 'allocating', initializing: 'dispatching', running: 'running' } as Record<string, string>)[props.executionPhase || '']
  return phase || ({ waiting: 'queued', ready: 'dispatching', dispatched: 'dispatching' } as Record<string, string>)[props.jobState || ''] || props.jobState || ''
})

let generation = 0
const pending = new Set<AbortController>()
function abortPending(): void {
  for (const controller of pending) controller.abort()
  pending.clear()
}
watch([canonicalId, () => props.active, () => props.authorized], () => {
  generation++
  abortPending()
  denied.value = false
}, { flush: 'sync' })
watch(permitted, (allowed) => {
  if (!allowed) {
    generation++
    abortPending()
    denied.value = true
  }
}, { flush: 'sync' })
onBeforeUnmount(() => { generation++; abortPending() })

function accessError(): Error {
  return Object.assign(new Error('Queue job detail access denied'), { response: { status: 403 } })
}

function rejectCurrent(serial: number): void {
  if (serial !== generation || denied.value) return
  denied.value = true
  abortPending()
  emit('access-denied')
}

// Scope both existing components to the exact current job. A lost authorization
// latches the entire drawer, cancels requests, and unmounts both child streams.
async function request<T>(method: 'get' | 'post', url: string, payload?: unknown, config?: TrainingRequestConfig): Promise<T> {
  const serial = generation
  const id = canonicalId.value
  const base = trainingEndpoints.jobs.detail(id)
  const pathname = url.split('?')[0]
  const getPaths = [base + '/logs', base + '/logs/export', base + '/resource-series']
  const postPaths = [base + '/log-stream-ticket', base + '/telemetry-stream-ticket']
  if (!client || !permitted() || denied.value || !(method === 'get' ? getPaths : postPaths).includes(pathname)) throw accessError()
  const controller = new AbortController()
  const originalSignal = config?.signal as AbortSignal | undefined
  const abort = () => controller.abort()
  if (originalSignal?.aborted) abort()
  else originalSignal?.addEventListener('abort', abort, { once: true })
  pending.add(controller)
  try {
    const scopedConfig = { ...config, signal: controller.signal, suppressErrorToast: true }
    const result = method === 'get' ? await client.get<T>(url, scopedConfig) : await client.post<T>(url, payload, scopedConfig)
    if (serial !== generation || !permitted() || denied.value) throw accessError()
    if (method === 'get' && pathname !== base + '/logs/export') {
      const body = unwrapTrainingApiPayload(result) as { job_id?: unknown } | null
      if (!body || typeof body.job_id !== 'string' || body.job_id.toLowerCase() !== id) throw accessError()
    }
    return result
  } catch (error: unknown) {
    const status = trainingApiErrorStatus(error)
    if (status === 401 || status === 403 || status === 404) rejectCurrent(serial)
    throw error
  } finally {
    pending.delete(controller)
    originalSignal?.removeEventListener('abort', abort)
  }
}
const scopedClient: TrainingHttpClient = {
  get: (url, config) => request('get', url, undefined, config),
  post: (url, data, config) => request('post', url, data, config),
  put: async () => { throw accessError() },
  putPresigned: async () => { throw accessError() },
  delete: async () => { throw accessError() },
}
provide('httpClient', scopedClient)
</script>

<style scoped>
.queue-job-live-details {
  display: grid;
  gap: 18px;
  min-inline-size: 0;
}
.queue-job-live-details__section {
  display: grid;
  gap: 8px;
  min-inline-size: 0;
}
.queue-job-live-details__section h3 {
  margin: 0;
  font-size: 0.875rem;
  font-weight: 600;
}
.queue-job-live-details :deep(.training-log-tail__viewport) {
  block-size: clamp(12rem, 32dvh, 22rem) !important;
}
.queue-job-live-details :deep(.training-log-tail__actions),
.queue-job-live-details :deep(.training-log-tail__stream-pills) {
  flex-wrap: wrap;
  min-inline-size: 0;
}
.queue-job-live-details :deep(.job-resource-charts__grid) {
  grid-template-columns: minmax(0, 1fr);
}
</style>
