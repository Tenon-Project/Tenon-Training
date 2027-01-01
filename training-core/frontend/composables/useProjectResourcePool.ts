import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { trainingApiErrorStatus, useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useProjectWriteUncertainty } from './useProjectWriteUncertainty.ts'
import { parseProjectResourcePoolBindings, parseProjectResourcePoolOptions, type ProjectResourcePoolBinding, type ProjectResourcePoolOption } from './projectResourcePool.ts'

export function useProjectResourcePool(options: { projectId: Readonly<Ref<string>>; ready: Readonly<Ref<boolean>>; active: Readonly<Ref<boolean>>; binding: Readonly<Ref<ProjectResourcePoolBinding | null>>; updated: (value: ProjectResourcePoolBinding | null) => void }) {
  const { apiCall, showSuccess } = useTrainingApi(), { t } = useTrainingI18n()
  const uncertainty = useProjectWriteUncertainty('resources')
  const pools = ref<ProjectResourcePoolOption[]>([]), selected = ref<string[]>([])
  const original = ref<ProjectResourcePoolBinding[]>([])
  const state = ref<'available' | 'forbidden' | 'error'>('forbidden'), loading = ref(false), saving = ref(false), saveError = ref(false)
  let generation = 0, destroyed = false, readController: AbortController | null = null, writeController: AbortController | null = null
  let loaded = false
  let scopeGeneration = 0, writeDispatched = false, writeUncertain = false
  let writeProject = ''
  const canSave = computed(() => options.ready.value && options.active.value && !loading.value && !saving.value && state.value === 'available'
    && JSON.stringify(selected.value) !== JSON.stringify(original.value.map(item => item.slug))
    && selected.value.every(id => pools.value.some(pool => pool.slug === id)))
  function reset() {
    if (writeDispatched) uncertainty.mark(writeProject)
    scopeGeneration++; writeUncertain = uncertainty.has(options.projectId.value)
    loaded = false
    generation++; readController?.abort(); writeController?.abort(); pools.value = []; selected.value = []; original.value = []
    state.value = 'forbidden'; loading.value = false; saveError.value = false
  }
  async function load(): Promise<void> {
    if (destroyed || loading.value || saving.value || !options.ready.value || !options.active.value) return
    loaded = false
    const serial = ++generation, id = options.projectId.value, abort = new AbortController(); readController?.abort(); readController = abort
    const current = () => !destroyed && serial === generation && options.ready.value && options.active.value && options.projectId.value === id
    pools.value = []; selected.value = []; original.value = []; loading.value = true; saveError.value = false
    try {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.resourcePoolOptions(id), { signal: abort.signal }), { silent: true })
      if (!current()) return
      const parsedPools = parseProjectResourcePoolOptions(response)
      const project = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.detail(id), { signal: abort.signal }), { silent: true })
      if (!current()) return
      original.value = parseProjectResourcePoolBindings(project, id)
      const binding = original.value[0] ?? null
      if (binding?.slug !== options.binding.value?.slug || binding?.name !== options.binding.value?.name) options.updated(binding)
      selected.value = original.value.map(item => item.slug)
      pools.value = parsedPools; state.value = 'available'
    } catch (error: unknown) { if (current()) state.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error' }
    finally { if (current()) { loading.value = false; loaded = !writeUncertain && !uncertainty.has(id) } }
  }
  async function save(): Promise<void> {
    if (!canSave.value || destroyed) return
    const serial = generation, id = options.projectId.value, target = [...selected.value], abort = new AbortController(); writeController = abort
    const writeScope = scopeGeneration
    const current = () => !destroyed && serial === generation && options.ready.value && options.active.value && options.projectId.value === id
    saving.value = true; saveError.value = false
    try {
      writeProject = id; writeDispatched = true; writeUncertain = true; loaded = false
      const response = await apiCall<unknown>(client => client.post(trainingEndpoints.projects.resourceSettings(id), { resource_pool_slugs: target, expected_resource_pool_slugs: original.value.map(item => item.slug) }, { signal: abort.signal }), { silent: true })
      if (writeScope === scopeGeneration) writeUncertain = false
      if (!current()) return
      original.value = parseProjectResourcePoolBindings(response, id, target)
      options.updated(original.value[0] ?? null)
      loaded = !uncertainty.has(id)
      showSuccess(t('training_core.projectDetail.resourcePool.messages.saved'))
    } catch (error: unknown) {
      if (writeDispatched) uncertainty.mark(id)
      if (current()) { saveError.value = true; if (trainingApiErrorStatus(error) === 403) { state.value = 'forbidden'; pools.value = [] } }
    } finally {
      if (writeController === abort) { writeController = null; saving.value = false; writeDispatched = false }
      if (!current() && !destroyed && options.ready.value && options.active.value) void load()
    }
  }
  watch([options.projectId, options.ready], () => { reset(); if (options.ready.value && options.active.value) void load() }, { immediate: true, flush: 'sync' })
  watch(options.active, active => {
    if (active) { if (!loaded && options.ready.value) void load(); return }
    generation++; readController?.abort(); if (!writeDispatched) writeController?.abort(); loading.value = false
    if (saving.value) { loaded = false; pools.value = []; state.value = 'forbidden' }
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { original, pools, selected, state, loading, saving, saveError, canSave, load, save }
}
