import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import { isNavigationFailure } from 'vue-router'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { canonicalUuid, sameUuid } from '../utils/uuid.ts'

export interface JobLifecycleSource {
  id: string
  project_id: string
  experiment_id: string
  state?: string
  execution_phase?: string
  archived_at?: string | null
  entrypoint?: string | null
  priority?: number | string | null
  max_runtime_seconds?: number | string | null
  gpu_request?: {
    kind?: string; count?: number | string; vendor?: string; min_memory_gb?: number | string; mig_profile?: string
  } | null
}

export interface JobCloneForm {
  entrypoint: string
  gpuCount: number | string
  priority: number | string
  maxRuntimeSeconds: number | string
  resumeCheckpointId: string
}

export interface CloneJobPayload {
  idempotency_key: string
  entrypoint: string
  gpu_request: { count: number; kind: string; vendor: string; min_memory_gb: number; mig_profile: string }
  priority: number
  max_runtime_seconds: number
  resume_checkpoint_id?: string
}

const terminal = new Set(['completed', 'failed', 'cancelled', 'preempted'])
const retryable = new Set(['failed', 'cancelled', 'preempted'])
const cancellable = new Set(['queued', 'allocating', 'dispatching', 'running', 'pending_approval', 'blocked_no_runner', 'pending_approval_unavailable'])
const knownStates = new Set([...terminal, ...cancellable])
const emptyClone = (): JobCloneForm => ({ entrypoint: '', gpuCount: 1, priority: 0, maxRuntimeSeconds: 3600, resumeCheckpointId: '' })

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function matchingJob(value: unknown, source: JobLifecycleSource): value is Record<string, unknown> {
  return record(value) && typeof value.id === 'string' && sameUuid(value.id, source.id)
    && typeof value.project_id === 'string' && sameUuid(value.project_id, source.project_id)
    && typeof value.experiment_id === 'string' && sameUuid(value.experiment_id, source.experiment_id)
}

function newJobId(value: unknown, source: JobLifecycleSource): string {
  if (!record(value) || typeof value.job_id !== 'string' || !/^(?:[a-f\d]{32}|[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12})$/i.test(value.job_id)
    || sameUuid(value.job_id, source.id) || typeof value.state !== 'string' || !knownStates.has(value.state)) throw new Error('Invalid resubmission response')
  const id = canonicalUuid(value.job_id)
  return `${id.slice(0, 8)}-${id.slice(8, 12)}-${id.slice(12, 16)}-${id.slice(16, 20)}-${id.slice(20)}`
}

function integer(value: string | number, minimum: number, maximum: number): boolean {
  return (typeof value === 'number' || typeof value === 'string') && value !== '' && String(value).trim() !== ''
    && Number.isSafeInteger(Number(value)) && Number(value) >= minimum && Number(value) <= maximum
}

function idempotencyKey(kind: 'retry' | 'clone'): string {
  return `ui-${kind}-${crypto.getRandomValues(new Uint32Array(4)).join('-')}`
}

export function useJobLifecycleActions(options: {
  job: Readonly<Ref<JobLifecycleSource | null>>
  canRead: Readonly<Ref<boolean>>
  canSubmit: Readonly<Ref<boolean>>
  canCancel: Readonly<Ref<boolean>>
  checkpointIds: Readonly<Ref<string[]>>
  canReadCheckpoints: Readonly<Ref<boolean>>
  canResume: Readonly<Ref<boolean>>
  reload: () => Promise<void>
  navigate: (path: string) => Promise<unknown>
}) {
  const { apiCall, showError, showSuccess } = useTrainingApi()
  const { t } = useTrainingI18n()
  const stopDialog = ref(false), archiveDialog = ref(false), cloneDialog = ref(false)
  const cancelling = ref(false), archiving = ref(false), retrying = ref(false), cloning = ref(false)
  const cloneForm = ref<JobCloneForm>(emptyClone())
  const cloneErrors = ref<Partial<Record<keyof JobCloneForm | 'source', string>>>({})
  const busy = computed(() => cancelling.value || archiving.value || retrying.value || cloning.value)
  const canStop = computed(() => options.canRead.value && options.canCancel.value && options.job.value?.execution_phase !== 'finalizing' && cancellable.has(options.job.value?.state || ''))
  const canArchive = computed(() => options.canRead.value && options.canSubmit.value && terminal.has(options.job.value?.state || '') && !options.job.value?.archived_at)
  const canRetry = computed(() => options.canRead.value && options.canSubmit.value && retryable.has(options.job.value?.state || ''))
  let generation = 0, destroyed = false, retryKey = '', cloneCompleted = false
  const cloneKeys = new Map<string, string>()

  function invalidate(): void {
    generation += 1
    stopDialog.value = false; archiveDialog.value = false; cloneDialog.value = false
    cancelling.value = false; archiving.value = false; retrying.value = false; cloning.value = false
    cloneErrors.value = {}
  }

  function capture(): { source: JobLifecycleSource; current: () => boolean } | null {
    const item = options.job.value
    if (destroyed || busy.value || !options.canRead.value || !item?.id || !item.project_id || !item.experiment_id) return null
    const source = { ...item }, serial = generation
    return { source, current: () => !destroyed && generation === serial && options.canRead.value
      && sameUuid(source.id, options.job.value?.id || '') && sameUuid(source.project_id, options.job.value?.project_id || '')
      && sameUuid(source.experiment_id, options.job.value?.experiment_id || '') }
  }

  function requestStop(): void {
    if (canStop.value && !busy.value) stopDialog.value = true
  }

  async function navigate(path: string, current: () => boolean): Promise<void> {
    try {
      const result = await options.navigate(path)
      if (isNavigationFailure(result) && current()) showError(t('training_core.jobDetail.messages.navigationFailed'))
    } catch {
      if (current()) showError(t('training_core.jobDetail.messages.navigationFailed'))
    }
  }

  function requestArchive(): void {
    if (canArchive.value && !busy.value) archiveDialog.value = true
  }

  function openCloneDialog(): void {
    if (!options.canSubmit.value || !capture()) return
    const source = options.job.value!
    cloneForm.value = { entrypoint: source.entrypoint || '', gpuCount: source.gpu_request?.count ?? 1,
      priority: source.priority ?? 0, maxRuntimeSeconds: source.max_runtime_seconds ?? 3600, resumeCheckpointId: '' }
    if (cloneCompleted) { cloneKeys.clear(); cloneCompleted = false }
    cloneErrors.value = {}
    cloneDialog.value = true
  }

  async function onCancel(): Promise<void> {
    const request = capture()
    if (!request || !stopDialog.value || !canStop.value) return
    const { source, current } = request
    cancelling.value = true
    try {
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.jobs.cancel(source.id), {}), { silent: true })
      if (!current() || !options.canCancel.value) return
      if (!matchingJob(response, source) || typeof response.state !== 'string' || !knownStates.has(response.state)) throw new Error('Invalid cancellation response')
      stopDialog.value = false
      showSuccess(t('training_core.jobDetail.messages.cancelRequested'))
      await options.reload()
    } catch {
      if (current() && options.canCancel.value) showError(t('training_core.jobDetail.messages.cancelFailed'))
    } finally { if (current()) cancelling.value = false }
  }

  async function onArchive(): Promise<void> {
    const request = capture()
    if (!request || !archiveDialog.value || !canArchive.value) return
    const { source, current } = request
    archiving.value = true
    try {
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.jobs.archive(source.id), {}), { silent: true })
      if (!current() || !options.canSubmit.value) return
      if (!matchingJob(response, source) || typeof response.archived_at !== 'string' || !Number.isFinite(Date.parse(response.archived_at))) throw new Error('Invalid archive response')
      archiveDialog.value = false
      showSuccess(t('training_core.jobDetail.messages.archived'))
      await navigate(`/plugins/training-core/experiments/${encodeURIComponent(source.experiment_id)}`, current)
    } catch {
      if (current() && options.canSubmit.value) showError(t('training_core.jobDetail.messages.archiveFailed'))
    } finally { if (current()) archiving.value = false }
  }

  async function confirmResubmission(response: unknown, source: JobLifecycleSource, kind: 'retry' | 'clone', current: () => boolean): Promise<string | null> {
    const id = newJobId(response, source)
    const detail = await apiCall<unknown>(client => client.get(trainingEndpoints.jobs.detail(id)), { silent: true })
    if (!current() || !options.canSubmit.value) return null
    if (!record(detail) || !matchingJob(detail, { ...source, id }) || detail.lineage_kind !== kind
      || typeof detail.derived_from_job_id !== 'string' || !sameUuid(detail.derived_from_job_id, source.id)) throw new Error('Invalid resubmitted job scope')
    return id
  }

  async function onRetry(): Promise<void> {
    const request = capture()
    if (!request || !canRetry.value) return
    const { source, current } = request
    retrying.value = true
    try {
      if (!retryKey) retryKey = idempotencyKey('retry')
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.jobs.retry(source.id), { idempotency_key: retryKey }), { silent: true })
      if (!current() || !options.canSubmit.value) return
      const id = await confirmResubmission(response, source, 'retry', current)
      if (!id) return
      showSuccess(t('training_core.jobDetail.messages.retryCreated'))
      await navigate(`/plugins/training-core/jobs/${id}`, current)
    } catch {
      if (current() && options.canSubmit.value) showError(t('training_core.jobDetail.messages.retryFailed'))
    } finally { if (current()) retrying.value = false }
  }

  function clonePayload(source: JobLifecycleSource): Omit<CloneJobPayload, 'idempotency_key'> | null {
    const form = cloneForm.value
    const errors: typeof cloneErrors.value = {}
    if (typeof form.entrypoint !== 'string' || !form.entrypoint.trim() || form.entrypoint.trim().length > 500) errors.entrypoint = t('training_core.jobDetail.clone.validation.entrypoint')
    if (!integer(form.gpuCount, 1, 4096)) errors.gpuCount = t('training_core.jobDetail.clone.validation.gpuCount')
    if (!integer(form.priority, -1000, 1000)) errors.priority = t('training_core.jobDetail.clone.validation.priority')
    if (!integer(form.maxRuntimeSeconds, 0, 604800)) errors.maxRuntimeSeconds = t('training_core.jobDetail.clone.validation.runtime')
    if (form.resumeCheckpointId && (!options.canResume.value || !options.checkpointIds.value.some(id => sameUuid(id, form.resumeCheckpointId)))) errors.resumeCheckpointId = t('training_core.jobDetail.clone.validation.checkpoint')
    const gpu = source.gpu_request
    if (typeof gpu?.vendor !== 'string' || !gpu.vendor || gpu.vendor.length > 32 || !integer(gpu.min_memory_gb ?? 0, 0, 1000000)) errors.source = t('training_core.jobDetail.clone.validation.source')
    cloneErrors.value = errors
    if (Object.keys(errors).length) return null
    return { entrypoint: form.entrypoint.trim(), priority: Number(form.priority), max_runtime_seconds: Number(form.maxRuntimeSeconds),
      gpu_request: { count: Number(form.gpuCount), kind: gpu?.kind || 'gpu', vendor: gpu!.vendor!, min_memory_gb: Number(gpu?.min_memory_gb ?? 0), mig_profile: gpu?.mig_profile || '' },
      ...(form.resumeCheckpointId ? { resume_checkpoint_id: form.resumeCheckpointId } : {}),
    }
  }

  async function onClone(): Promise<void> {
    const request = capture()
    if (!request || !cloneDialog.value || !options.canSubmit.value) return
    const { source, current } = request
    const payload = clonePayload(source)
    if (!payload) return
    const fingerprint = JSON.stringify(payload)
    cloning.value = true
    try {
      if (!cloneKeys.has(fingerprint)) cloneKeys.set(fingerprint, idempotencyKey('clone'))
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.jobs.clone(source.id), { ...payload, idempotency_key: cloneKeys.get(fingerprint)! }), { silent: true })
      if (!current() || !options.canSubmit.value) return
      const id = await confirmResubmission(response, source, 'clone', current)
      if (!id) return
      cloneCompleted = true
      cloneDialog.value = false
      showSuccess(t('training_core.jobDetail.messages.cloneCreated'))
      await navigate(`/plugins/training-core/jobs/${id}`, current)
    } catch {
      if (current() && options.canSubmit.value) showError(t('training_core.jobDetail.messages.cloneFailed'))
    } finally { if (current()) cloning.value = false }
  }

  watch(() => [options.job.value?.id, options.job.value?.project_id, options.job.value?.experiment_id], (next, previous) => {
    if (next.every((value, index) => value === previous[index])) return
    invalidate(); retryKey = ''; cloneKeys.clear(); cloneCompleted = false; cloneForm.value = emptyClone()
  }, { flush: 'sync' })
  watch([options.canRead, options.canSubmit, options.canCancel], invalidate, { flush: 'sync' })
  watch(options.canReadCheckpoints, () => { if (cloneForm.value.resumeCheckpointId) invalidate() }, { flush: 'sync' })
  watch(() => options.job.value?.state, () => {
    if (!canStop.value) stopDialog.value = false
    if (!canArchive.value) archiveDialog.value = false
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; invalidate() })
  return { stopDialog, archiveDialog, cloneDialog, cancelling, archiving, retrying, cloning, cloneForm, cloneErrors,
    busy, canStop, canArchive, canRetry, requestStop, requestArchive, openCloneDialog, onCancel, onArchive, onRetry, onClone }
}
