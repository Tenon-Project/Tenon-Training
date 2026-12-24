import { computed, onUnmounted, ref, watch, type Ref } from 'vue'
import { useTrainingApi, trainingApiErrorMessage } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useDeleteApproval } from './useDeleteApproval.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { sameUuid } from '../utils/uuid.ts'

interface DeletionJob {
  id: string
  project_id: string
  experiment_id: string
  name?: string | null
  state?: string
  can_delete?: boolean
  delete_block_reason?: string
}
interface DeleteReceipt {
  job_id?: string
  deleted?: boolean
  state?: string
  approval_id?: string
  storage_cleanup_pending?: boolean
  preserved_references?: number
}
const terminal = new Set(['completed', 'failed', 'cancelled', 'preempted'])

export function useJobDelete(options: {
  job: Readonly<Ref<DeletionJob | null>>
  canDeletePermission: Readonly<Ref<boolean>>
  lifecycleBusy: Readonly<Ref<boolean>>
  navigate: (path: string) => Promise<unknown>
}) {
  const { apiCall, confirm, showSuccess, showInfo, showError, showWarning } = useTrainingApi()
  const { t } = useTrainingI18n()
  const approval = useDeleteApproval()
  const deleting = ref(false)
  const terminalAndPermitted = computed(() => options.canDeletePermission.value && terminal.has(options.job.value?.state || ''))
  const canDelete = computed(() => terminalAndPermitted.value && options.job.value?.can_delete === true)
  const blockReason = computed(() => terminalAndPermitted.value && !canDelete.value && typeof options.job.value?.delete_block_reason === 'string'
    ? options.job.value.delete_block_reason : '')
  let generation = 0, destroyed = false
  watch(() => options.job.value?.id, () => { generation += 1; deleting.value = false })
  onUnmounted(() => { destroyed = true; generation += 1 })

  function bound(result: DeleteReceipt | null, id: string): result is DeleteReceipt {
    return result !== null && typeof result === 'object' && typeof result.job_id === 'string' && sameUuid(result.job_id, id)
  }

  async function requestDelete(): Promise<void> {
    const job = options.job.value
    if (!job || !canDelete.value || options.lifecycleBusy.value || deleting.value || destroyed) return
    const serial = generation
    const current = () => !destroyed && serial === generation && options.canDeletePermission.value
      && sameUuid(options.job.value?.id || '', job.id) && sameUuid(options.job.value?.project_id || '', job.project_id)
      && sameUuid(options.job.value?.experiment_id || '', job.experiment_id)
    deleting.value = true
    try {
      if (!await confirm(t('training_core.jobDelete.title', '永久删除此任务？'),
        t('training_core.jobDelete.confirm', '任务“{name}”及其专属日志和产物将一并删除，不可撤销；独立引用保留。需要通过安全审批。', { name: job.name || job.id }), 'error')) return
      if (!current() || !canDelete.value || options.lifecycleBusy.value) return
      const originalPayload = { confirm: true, ...approval.payload(job.id) }
      const submit = () => apiCall<DeleteReceipt>(client => client.post(
        trainingEndpoints.jobs.delete(job.id), originalPayload), { silent: true })
      let result = await submit()
      if (!current()) return
      if (!bound(result, job.id)) throw new Error(t('training_core.jobDelete.invalidReceipt', '任务删除回执无效'))
      if (result.deleted !== true) {
        // Reuse the actual host Guard flow. Approval is not proof of deletion:
        // verify the same idempotent operation's authoritative receipt again.
        if (!await approval.completed(job.id, result, current) || !current()) return
        result = await submit()
        if (!current()) return
        if (!bound(result, job.id)) throw new Error(t('training_core.jobDelete.invalidReceipt', '任务删除回执无效'))
      }
      if (result.deleted !== true || !['deleted','already_deleted'].includes(result.state || '')
        || typeof result.storage_cleanup_pending !== 'boolean') {
        showWarning(t('training_core.jobDelete.pending', '审批结果尚未确认任务删除，请稍后查看。')); return
      }
      if (result.storage_cleanup_pending) showInfo(t('training_core.jobDelete.cleanupPending', '任务已删除，专属数据正在后台清理'))
      else showSuccess(t('training_core.jobDelete.deleted', '任务已删除'))
      if (typeof result.preserved_references === 'number' && result.preserved_references > 0)
        showInfo(t('training_core.jobDelete.preserved', '已保留 {count} 项独立引用', { count: result.preserved_references }))
      await options.navigate('/plugins/training-core/experiments/' + encodeURIComponent(job.experiment_id))
    } catch (error) {
      if (current()) showError(trainingApiErrorMessage(error, t('training_core.jobDelete.failed', '任务删除失败，请重试')))
    } finally { if (current()) deleting.value = false }
  }

  return { canDelete, blockReason, deleting, requestDelete }
}
