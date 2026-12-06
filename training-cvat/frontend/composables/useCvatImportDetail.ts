import { computed, onUnmounted, shallowRef, watch, type Ref } from 'vue'
import { useRouter } from 'vue-router'
import { cvatEndpoints } from './cvatEndpoints.ts'
import { parseCvatImportRun } from './cvatImportParsers.ts'
import { cvatImportStatusMeta } from './cvatImportPresentation.ts'
import { useCvatApi } from './useCvatApi.ts'
import { useCvatI18n } from './useCvatI18n.ts'
import { useCvatPolling } from './useCvatPolling.ts'
import type { CvatImportRunSummary } from '../cvatImportTypes.ts'

export function useCvatImportDetail(projectId: Ref<string>, importRunId: Ref<string>) {
  const router = useRouter()
  const { apiCall, notify, hasPermission } = useCvatApi()
  const { t } = useCvatI18n()
  const run = shallowRef<CvatImportRunSummary | null>(null)
  const loadingNow = shallowRef(false)
  const loadError = shallowRef(false)
  const refreshError = shallowRef(false)
  const cancelConfirmDialog = shallowRef(false)
  const actionBusy = shallowRef<'cancel' | 'retry' | ''>('')
  const actionError = shallowRef<'cancel' | 'retry' | ''>('')
  const statusMeta = computed(() => cvatImportStatusMeta(run.value?.status || 'queued', t))
  const terminal = computed(() => Boolean(run.value && statusMeta.value.terminal))
  const canCancel = computed(() => hasPermission('plugin.training-cvat.import.cancel') && Boolean(run.value && !terminal.value))
  const canRetry = computed(() => hasPermission('plugin.training-cvat.import.write') && run.value?.status === 'failed')
  let controller: AbortController | null = null
  let sequence = 0
  let epoch = 0
  let destroyed = false
  const polling = useCvatPolling(() => load(true), { onInactive: () => stopRead() })

  function stopRead(): void {
    sequence += 1
    controller?.abort()
    controller = null
    loadingNow.value = false
  }

  function scheduleRefresh(): void {
    polling.schedule(Boolean(run.value) && !terminal.value && !actionBusy.value)
  }

  async function load(silent = false): Promise<void> {
    if (destroyed || loadingNow.value || actionBusy.value) return
    const scope = { projectId: projectId.value, importRunId: importRunId.value }
    const requestEpoch = epoch
    const requestSequence = ++sequence
    const request = new AbortController()
    controller = request
    loadingNow.value = true
    if (!silent) loadError.value = false
    const current = () => !destroyed && !request.signal.aborted && requestEpoch === epoch && requestSequence === sequence
    try {
      const result = await apiCall<unknown>(client => client.get(
        cvatEndpoints.importDetail(scope.projectId, scope.importRunId), { signal: request.signal },
      ), true)
      if (!current()) return
      run.value = parseCvatImportRun(result, scope)
      refreshError.value = false
    } catch {
      if (!current()) return
      if (!silent) {
        run.value = null
        loadError.value = true
      } else if (run.value) refreshError.value = true
    } finally {
      if (current()) {
        loadingNow.value = false
        controller = null
        scheduleRefresh()
      }
    }
  }

  function refreshNow(): void {
    if (loadingNow.value || actionBusy.value) return
    polling.reset()
    refreshError.value = false
    void load()
  }

  function requestCancel(): void {
    if (canCancel.value && !actionBusy.value) cancelConfirmDialog.value = true
  }

  async function act(kind: 'cancel' | 'retry'): Promise<void> {
    if (destroyed || actionBusy.value || (kind === 'cancel' ? !canCancel.value || !cancelConfirmDialog.value : !canRetry.value)) return
    const scope = { projectId: projectId.value, importRunId: importRunId.value }
    const actionEpoch = epoch
    const current = () => !destroyed && actionEpoch === epoch
    polling.cancel()
    stopRead()
    cancelConfirmDialog.value = false
    actionBusy.value = kind
    actionError.value = ''
    try {
      const result = await apiCall<unknown>(client => client.post(
        kind === 'cancel' ? cvatEndpoints.cancelImport(scope.projectId, scope.importRunId) : cvatEndpoints.retryImport(scope.projectId, scope.importRunId), {},
      ), true)
      if (!current()) return
      const next = parseCvatImportRun(result, kind === 'cancel' ? scope : { projectId: scope.projectId })
      if (kind === 'cancel') {
        run.value = next
        if (next.status === 'cancelled') notify(t('training_cvat.detail.messages.cancelled', '导入已取消，没有生成数据集版本'), 'success')
      } else {
        await router.replace(`/plugins/training-cvat/projects/${encodeURIComponent(scope.projectId)}/imports/${encodeURIComponent(next.id)}`)
        if (!destroyed && projectId.value === scope.projectId && importRunId.value === next.id) {
          notify(t('training_cvat.detail.messages.retryCreated', '已创建新的导入任务'), 'success')
        }
      }
    } catch {
      if (current()) actionError.value = kind
    } finally {
      actionBusy.value = ''
      if (!destroyed) {
        if (actionEpoch !== epoch) void load()
        else scheduleRefresh()
      }
    }
  }

  watch([projectId, importRunId], () => {
    epoch += 1
    polling.reset()
    stopRead()
    run.value = null
    loadError.value = false
    refreshError.value = false
    actionError.value = ''
    cancelConfirmDialog.value = false
    void load()
  }, { immediate: true, flush: 'sync' })
  onUnmounted(() => {
    destroyed = true
    epoch += 1
    polling.cancel()
    stopRead()
  })

  return { run, loadingNow, loadError, refreshError, cancelConfirmDialog, actionBusy, actionError,
    statusMeta, terminal, canCancel, canRetry, refreshNow, requestCancel,
    cancel: () => act('cancel'), retry: () => act('retry') }
}
