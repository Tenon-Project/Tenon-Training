import { onUnmounted, ref, watch, type Ref } from 'vue'
import type { CodeRepository, CodeSnapshot } from './codeDeliveryParsers.ts'
import { parseProjectCodeSummary, parseProjectMembers, type ProjectMemberPreview } from './projectSummaryParsers.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { trainingApiErrorStatus, useTrainingApi } from './useTrainingApi.ts'

export function useProjectSummary(options: { projectId: Readonly<Ref<string>>; ready: Readonly<Ref<boolean>> }) {
  const { apiCall } = useTrainingApi()
  const repositories = ref<CodeRepository[]>([]), snapshots = ref<CodeSnapshot[]>([]), members = ref<ProjectMemberPreview[]>([])
  const codeState = ref<'available' | 'forbidden' | 'error'>('forbidden'), memberState = ref<'available' | 'forbidden' | 'error'>('forbidden')
  const codeLoading = ref(false), memberLoading = ref(false)
  let codeSerial = 0, memberSerial = 0, destroyed = false
  let codeController: AbortController | null = null, memberController: AbortController | null = null
  function reset(): void {
    codeSerial++; memberSerial++; codeController?.abort(); memberController?.abort()
    repositories.value = []; snapshots.value = []; members.value = []
    codeState.value = 'forbidden'; memberState.value = 'forbidden'; codeLoading.value = false; memberLoading.value = false
  }
  async function loadCode(): Promise<void> {
    codeController?.abort(); const generation = ++codeSerial, id = options.projectId.value, abort = new AbortController(); codeController = abort
    repositories.value = []; snapshots.value = []
    if (!id || !options.ready.value || destroyed) { codeState.value = 'forbidden'; codeLoading.value = false; return }
    const current = () => !destroyed && generation === codeSerial && id === options.projectId.value && options.ready.value
    codeLoading.value = true
    try {
      const [repos, codes] = await Promise.all([
        apiCall<unknown>(c => c.get(trainingEndpoints.code.repositories(id), { signal: abort.signal }), { silent: true }),
        apiCall<unknown>(c => c.get(trainingEndpoints.code.snapshots(id), { signal: abort.signal }), { silent: true }),
      ])
      if (!current()) return
      const parsed = parseProjectCodeSummary(repos, codes, id)
      repositories.value = parsed.repositories; snapshots.value = parsed.snapshots; codeState.value = 'available'
    } catch (error: unknown) {
      if (current()) codeState.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error'
    } finally { if (current()) codeLoading.value = false }
  }
  async function loadMembers(): Promise<void> {
    memberController?.abort(); const generation = ++memberSerial, id = options.projectId.value, abort = new AbortController(); memberController = abort
    members.value = []
    if (!id || !options.ready.value || destroyed) { memberState.value = 'forbidden'; memberLoading.value = false; return }
    const current = () => !destroyed && generation === memberSerial && id === options.projectId.value && options.ready.value
    memberLoading.value = true
    try {
      const response = await apiCall<unknown>(c => c.get(trainingEndpoints.projects.members(id), { signal: abort.signal }), { silent: true })
      if (!current()) return
      members.value = parseProjectMembers(response); memberState.value = 'available'
    } catch (error: unknown) {
      if (current()) memberState.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error'
    } finally { if (current()) memberLoading.value = false }
  }
  watch([options.projectId, options.ready], reset, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { repositories, snapshots, members, codeState, memberState, codeLoading, memberLoading, loadCode, loadMembers, reset }
}
