import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { trainingApiErrorStatus, useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { parseProjectSecret, parseProjectSecrets, parseSecretDeletion, projectSecretForm, type ProjectSecretForm, type ProjectSecretMetadata } from './projectSecrets.ts'
import { sameUuid } from '../utils/uuid.ts'
import { useProjectWriteUncertainty } from './useProjectWriteUncertainty.ts'
export function useProjectSecrets(options: { projectId: Readonly<Ref<string>>; ready: Readonly<Ref<boolean>>; canManage: Readonly<Ref<boolean>>; active: Readonly<Ref<boolean>> }) {
  const { apiCall, confirm, showSuccess, showError } = useTrainingApi(), { t } = useTrainingI18n()
  const uncertainty = useProjectWriteUncertainty('secrets')
  const items = ref<ProjectSecretMetadata[]>([]), form = ref<ProjectSecretForm>({ name: '', value: '', description: '' })
  const state = ref<'available' | 'error' | 'forbidden'>('forbidden'), loading = ref(false), busy = ref(false), writeError = ref(false), busyId = ref(''), copying = ref(false)
  let generation = 0, destroyed = false, readController: AbortController | null = null, writeController: AbortController | null = null
  let loaded = false
  let scopeGeneration = 0, writeDispatched = false, writeUncertain = false
  let writeProject = ''
  const available = () => !destroyed && options.ready.value && options.active.value
  const canWrite = computed(() => available() && options.canManage.value && state.value === 'available' && !loading.value && !busy.value)
  function clearValue() { form.value.value = '' }
  function reset() { if (writeDispatched) uncertainty.mark(writeProject); scopeGeneration++; writeUncertain = uncertainty.has(options.projectId.value); loaded = false; generation++; readController?.abort(); writeController?.abort(); clearValue(); form.value = { name: '', value: '', description: '' }; items.value = []; state.value = 'forbidden'; loading.value = false; writeError.value = false }
  async function load(): Promise<void> {
    if (!available() || loading.value || busy.value) return
    loaded = false
    const serial = ++generation, id = options.projectId.value, abort = new AbortController(); readController?.abort(); readController = abort
    const current = () => available() && serial === generation && id === options.projectId.value
    items.value = []; loading.value = true; writeError.value = false
    try { const response = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.secrets(id), { signal: abort.signal }), { silent: true }); if (current()) { items.value = parseProjectSecrets(response, id); state.value = 'available' } }
    catch (error: unknown) { if (current()) state.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error' }
    finally { if (current()) { loading.value = false; loaded = !writeUncertain && !uncertainty.has(id) } }
  }
  const find = (id: string) => items.value.find(item => sameUuid(item.id, id) && sameUuid(item.project_id, options.projectId.value))
  async function write(action: 'create' | 'delete', id = ''): Promise<void> {
    if (!canWrite.value || (action === 'delete' && !find(id))) return
    let payload: ProjectSecretForm | Record<string, never>
    try { payload = action === 'create' ? projectSecretForm(form.value) : {} } catch { writeError.value = true; return }
    const serial = generation, projectId = options.projectId.value, abort = new AbortController(); writeController = abort
    const writeScope = scopeGeneration
    const current = () => available() && options.canManage.value && serial === generation && projectId === options.projectId.value
    busy.value = true; busyId.value = id || 'create'; writeError.value = false
    try {
      if (action === 'delete') { const accepted = await confirm(t('training_core.projectDetail.secrets.confirm.title'), t('training_core.projectDetail.secrets.confirm.description', { name: find(id)!.name }), 'error'); if (!accepted || !current() || !find(id)) return }
      const endpoint = action === 'create' ? trainingEndpoints.projects.createSecret(projectId) : trainingEndpoints.projects.deleteSecret(projectId, id)
      writeProject = projectId; writeDispatched = true; writeUncertain = true; loaded = false
      const response = await apiCall<unknown>(client => client.post(endpoint, payload, { signal: abort.signal }), { silent: true })
      if (writeScope === scopeGeneration) writeUncertain = false
      if (!current()) return
      if (action === 'delete') { parseSecretDeletion(response, id); items.value = items.value.filter(item => !sameUuid(item.id, id)); showSuccess(t('training_core.projectDetail.secrets.messages.deleted')) }
      else { const result = parseProjectSecret(response, projectId); if (!('name' in payload) || result.name !== payload.name) throw new Error('Invalid secret name response'); items.value = [...items.value.filter(item => !sameUuid(item.id, result.id)), result]; clearValue(); form.value = { name: '', value: '', description: '' }; showSuccess(t('training_core.projectDetail.secrets.messages.created')) }
      loaded = !uncertainty.has(projectId)
    } catch (error: unknown) { if (writeDispatched) uncertainty.mark(projectId); if (current()) { writeError.value = true; if (trainingApiErrorStatus(error) === 403) { state.value = 'forbidden'; items.value = []; clearValue() } } }
    finally { if (writeController === abort) { writeController = null; busy.value = false; busyId.value = ''; writeDispatched = false } if (!current() && available()) void load() }
  }
  async function copyReference(id: string): Promise<void> {
    if (!available() || loading.value || state.value !== 'available' || copying.value) return
    const item = find(id); if (!item) return
    const serial = generation; copying.value = true
    try { await navigator.clipboard.writeText(item.host_secret_ref); if (serial === generation && available()) showSuccess(t('training_core.projectDetail.secrets.messages.copied')) }
    catch { if (serial === generation && available()) showError(t('training_core.projectDetail.secrets.errors.copyFailed')) }
    finally { copying.value = false }
  }
  watch([options.projectId, options.ready, options.canManage], () => { reset(); if (available()) void load() }, { immediate: true, flush: 'sync' })
  watch(options.active, active => {
    if (active) { if (!loaded && available()) void load(); return }
    generation++; readController?.abort(); if (!writeDispatched) writeController?.abort(); loading.value = false
    clearValue(); form.value = { name: '', value: '', description: '' }
    if (busy.value) { loaded = false; items.value = []; state.value = 'forbidden' }
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { items, form, state, loading, busy, busyId, writeError, canWrite, copying, load, find, clearValue, create: () => write('create'), remove: (id: string) => write('delete', id), copyReference }
}
