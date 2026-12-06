import { onUnmounted, ref, watch, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { trainingApiErrorStatus, useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useProjectWriteUncertainty } from './useProjectWriteUncertainty.ts'
import { notificationDraft, parseProjectNotificationPreferences, type ProjectNotificationDraft, type ProjectNotificationPreferences } from './projectNotificationPreferences.ts'

export function useProjectNotificationPreferences(options: { projectId: Readonly<Ref<string>>; ready: Readonly<Ref<boolean>>; active: Readonly<Ref<boolean>> }) {
  const { apiCall, showSuccess } = useTrainingApi(), { t } = useTrainingI18n()
  const uncertainty = useProjectWriteUncertainty('notifications')
  const preferences = ref<ProjectNotificationPreferences | null>(null), draft = ref<ProjectNotificationDraft | null>(null)
  const state = ref<'available' | 'forbidden' | 'error'>('forbidden'), loading = ref(false), saving = ref(false), saveError = ref(false)
  let generation = 0, destroyed = false, controller: AbortController | null = null, writeController: AbortController | null = null
  let loaded = false
  let scopeGeneration = 0, writeDispatched = false, writeUncertain = false
  let writeProject = ''
  function reset() {
    if (writeDispatched) uncertainty.mark(writeProject)
    scopeGeneration++; writeUncertain = uncertainty.has(options.projectId.value)
    loaded = false
    generation++; controller?.abort(); controller = null; writeController?.abort()
    preferences.value = null; draft.value = null; state.value = 'forbidden'; loading.value = false; saveError.value = false
  }
  async function load(): Promise<void> {
    if (loading.value || saving.value || destroyed || !options.ready.value || !options.active.value) return
    loaded = false
    const serial = ++generation, id = options.projectId.value, abort = new AbortController(); controller?.abort(); controller = abort
    const current = () => !destroyed && serial === generation && options.ready.value && options.active.value && options.projectId.value === id
    preferences.value = null; draft.value = null; loading.value = true; saveError.value = false
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.notificationPreferences(id), { signal: abort.signal }), { silent: true })
      if (!current()) return
      const parsed = parseProjectNotificationPreferences(response, id)
      preferences.value = parsed; draft.value = notificationDraft(parsed); state.value = 'available'
    } catch (error: unknown) {
      if (current()) state.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error'
    } finally { if (current()) { loading.value = false; loaded = !writeUncertain && !uncertainty.has(id) } }
  }
  async function save(): Promise<void> {
    if (destroyed || !options.ready.value || !options.active.value || loading.value || saving.value || state.value !== 'available' || !preferences.value || !draft.value) return
    let payload: ProjectNotificationDraft
    try { payload = notificationDraft(draft.value) } catch { saveError.value = true; return }
    const serial = generation, id = options.projectId.value, userId = preferences.value.user_id
    const writeScope = scopeGeneration
    const current = () => !destroyed && serial === generation && options.ready.value && options.active.value && options.projectId.value === id
    const abort = new AbortController(); writeController = abort
    saving.value = true; saveError.value = false
    try {
      writeProject = id; writeDispatched = true; writeUncertain = true; loaded = false
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.projects.notificationPreferences(id), payload, { signal: abort.signal }), { silent: true })
      if (writeScope === scopeGeneration) writeUncertain = false
      if (!current()) return
      const parsed = parseProjectNotificationPreferences(response, id)
      if (parsed.user_id !== userId) throw new Error('Invalid notification preference user')
      preferences.value = parsed; draft.value = notificationDraft(parsed)
      loaded = !uncertainty.has(id)
      showSuccess(t('training_core.projectDetail.notifications.messages.saved'))
    } catch (error: unknown) {
      if (writeDispatched) uncertainty.mark(id)
      if (current()) { saveError.value = true; if (trainingApiErrorStatus(error) === 403) { state.value = 'forbidden'; draft.value = null; preferences.value = null } }
    } finally {
      if (writeController === abort) { writeController = null; saving.value = false; writeDispatched = false }
      if (!current() && !destroyed && options.ready.value && options.active.value) void load()
    }
  }
  watch([options.projectId, options.ready], () => { reset(); if (options.ready.value && options.active.value) void load() }, { immediate: true, flush: 'sync' })
  watch(options.active, active => {
    if (active) { if (!loaded && options.ready.value) void load(); return }
    generation++; controller?.abort(); if (!writeDispatched) writeController?.abort(); loading.value = false
    if (saving.value) { loaded = false; preferences.value = null }
    draft.value = preferences.value ? notificationDraft(preferences.value) : null
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { preferences, draft, state, loading, saving, saveError, load, save }
}
