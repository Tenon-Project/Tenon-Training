import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import { useTrainingApi, trainingApiErrorStatus } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { parseProjectWebhook, parseProjectWebhooks, parseWebhookDeletion, webhookForm, type ProjectWebhook, type ProjectWebhookForm } from './projectWebhooks.ts'
import { sameUuid } from '../utils/uuid.ts'
import { useProjectWriteUncertainty } from './useProjectWriteUncertainty.ts'
export function useProjectWebhooks(options: { projectId: Readonly<Ref<string>>; ready: Readonly<Ref<boolean>>; active: Readonly<Ref<boolean>> }) {
  const { apiCall, confirm, showSuccess } = useTrainingApi(), { t } = useTrainingI18n()
  const uncertainty = useProjectWriteUncertainty('webhooks')
  const items = ref<ProjectWebhook[]>([]), state = ref<'available' | 'error' | 'forbidden'>('forbidden')
  const loading = ref(false), busy = ref(false), writeError = ref(false), busyId = ref('')
  const emptyForm = (): ProjectWebhookForm => ({ name: '', url: '', events: ['job.failed'], enabled: true })
  const form = ref<ProjectWebhookForm>(emptyForm())
  let generation = 0, destroyed = false, readController: AbortController | null = null, writeController: AbortController | null = null
  let loaded = false
  let scopeGeneration = 0, writeDispatched = false, writeUncertain = false
  let writeProject = ''
  let createFingerprint = '', createKey = ''
  const canWrite = computed(() => !destroyed && options.ready.value && options.active.value && state.value === 'available' && !loading.value && !busy.value)
  function reset() { if (writeDispatched) uncertainty.mark(writeProject); scopeGeneration++; writeUncertain = uncertainty.has(options.projectId.value); loaded = false; generation++; readController?.abort(); writeController?.abort(); items.value = []; form.value = emptyForm(); state.value = 'forbidden'; loading.value = false; writeError.value = false }
  async function load(): Promise<void> {
    if (destroyed || !options.ready.value || !options.active.value || loading.value || busy.value) return
    loaded = false
    const serial = ++generation, id = options.projectId.value, abort = new AbortController(); readController?.abort(); readController = abort
    const current = () => !destroyed && generation === serial && options.ready.value && options.active.value && id === options.projectId.value
    items.value = []; loading.value = true; writeError.value = false
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.webhooks(id), { signal: abort.signal }), { silent: true })
      if (current()) { items.value = parseProjectWebhooks(response, id); state.value = 'available' }
    } catch (error: unknown) { if (current()) state.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error' }
    finally { if (current()) { loading.value = false; loaded = !writeUncertain && !uncertainty.has(id) } }
  }
  function find(id: string): ProjectWebhook | undefined { return items.value.find(item => sameUuid(item.id, id) && sameUuid(item.project_id, options.projectId.value)) }
  async function write(action: 'create' | 'toggle' | 'delete', id = ''): Promise<void> {
    if (!canWrite.value || (action !== 'create' && !find(id))) return
    const serial = generation, projectId = options.projectId.value
    const writeScope = scopeGeneration
    const current = () => !destroyed && serial === generation && options.ready.value && options.active.value && options.projectId.value === projectId
    let payload: ProjectWebhookForm | { enabled: boolean } | Record<string, never>
    try { payload = action === 'create' ? webhookForm(form.value) : action === 'toggle' ? { enabled: !find(id)!.enabled } : {} } catch { writeError.value = true; return }
    busy.value = true; busyId.value = id || 'create'; writeError.value = false
    const abort = new AbortController(); writeController = abort
    try {
      if (action === 'delete') {
        const accepted = await confirm(t('training_core.projectDetail.webhooks.confirm.title'), t('training_core.projectDetail.webhooks.confirm.description', { name: find(id)!.name }), 'error')
        if (!accepted || !current() || !find(id)) return
      }
      const endpoint = action === 'create' ? trainingEndpoints.projects.createWebhook(projectId) : action === 'toggle' ? trainingEndpoints.projects.updateWebhook(projectId, id) : trainingEndpoints.projects.deleteWebhook(projectId, id)
      if (action === 'create') {
        const fingerprint = `${projectId}:${JSON.stringify(payload)}`
        if (fingerprint !== createFingerprint) { createFingerprint = fingerprint; createKey = crypto.randomUUID() }
      }
      writeProject = projectId; writeDispatched = true; writeUncertain = true; loaded = false
      const response = await apiCall<unknown>(client => client.post(endpoint, payload, { signal: abort.signal, ...(action === 'create' ? { headers: { 'Idempotency-Key': createKey } } : {}) }), { silent: true })
      if (writeScope === scopeGeneration) writeUncertain = false
      if (!current()) return
      if (action === 'delete') { parseWebhookDeletion(response, id); items.value = items.value.filter(item => !sameUuid(item.id, id)); showSuccess(t('training_core.projectDetail.webhooks.messages.deleted')) }
      else {
        const result = parseProjectWebhook(response, projectId)
        if (!('enabled' in payload) || result.enabled !== payload.enabled) throw new Error('Invalid webhook enabled response')
        if (action === 'toggle' && (!sameUuid(result.id, id) || !('enabled' in payload) || result.enabled !== payload.enabled)) throw new Error('Invalid webhook response')
        if (action === 'create') { items.value = [...items.value.filter(item => !sameUuid(item.id, result.id)), result]; form.value = emptyForm(); createFingerprint = ''; createKey = ''; showSuccess(t('training_core.projectDetail.webhooks.messages.created')) }
        else items.value = items.value.map(item => sameUuid(item.id, id) ? result : item)
      }
      loaded = !uncertainty.has(projectId)
    } catch (error: unknown) { if (writeDispatched) uncertainty.mark(projectId); if (current()) { writeError.value = true; if (trainingApiErrorStatus(error) === 403) { state.value = 'forbidden'; items.value = [] } } }
    finally { if (writeController === abort) { writeController = null; busy.value = false; busyId.value = ''; writeDispatched = false } if (!current() && !destroyed && options.ready.value && options.active.value) void load() }
  }
  watch([options.projectId, options.ready], () => { reset(); if (options.ready.value && options.active.value) void load() }, { immediate: true, flush: 'sync' })
  watch(options.active, active => {
    if (active) { if (!loaded && options.ready.value) void load(); return }
    generation++; readController?.abort(); if (!writeDispatched) writeController?.abort(); loading.value = false; form.value = emptyForm()
    if (busy.value) { loaded = false; items.value = []; state.value = 'forbidden' }
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { items, form, state, loading, busy, busyId, writeError, canWrite, find, load, create: () => write('create'), toggle: (id: string) => write('toggle', id), remove: (id: string) => write('delete', id) }
}
