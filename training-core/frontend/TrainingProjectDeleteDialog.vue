<template>
  <v-dialog
    :model-value="modelValue"
    max-width="560"
    persistent
    scrollable
    @update:model-value="handleDialogModelUpdate"
  >
    <v-card class="training-project-delete-dialog">
      <v-card-title class="training-project-delete-dialog__header">
        <v-icon class="training-project-delete-dialog__icon" icon="mdi-delete-outline" />
        <div class="training-project-delete-dialog__title">
          <h2>{{ t('training_core.projectDelete.title', '删除训练项目') }}</h2>
        </div>
        <v-btn
          icon="mdi-close"
          variant="text"
          density="comfortable"
          class="training-project-delete-dialog__close"
          :disabled="deleting && !canCloseInBackground"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="training-project-delete-close"
          @click="close"
        />
      </v-card-title>

      <v-divider />

      <v-card-text class="training-project-delete-dialog__body">
        <div class="training-project-delete-dialog__warning">
          <v-icon icon="mdi-alert" />
          <p>{{ t('training_core.projectDelete.warningSummary', '审批通过后会永久删除下面列出的项目资源，此操作不可恢复。') }}</p>
        </div>
        <div class="training-project-delete-dialog__field">
          <span>{{ t('training_core.projectDelete.fields.project', '项目') }}</span>
          <strong data-test="training-project-delete-name">{{ displayProjectName }}</strong>
        </div>

        <v-progress-linear v-if="previewLoading" indeterminate color="primary" aria-label="Loading" />
        <v-alert v-if="previewError" type="error" variant="tonal" density="compact" role="alert">
          {{ previewError }}
          <v-btn size="small" variant="text" @click="loadPreview">{{ t('training_core.projectDelete.preview.retry', '重新预检') }}</v-btn>
        </v-alert>
        <template v-if="preview">
          <section class="training-project-delete-dialog__preview">
            <h3>{{ t('training_core.projectDelete.preview.scope', '本次删除范围') }}</h3>
            <details v-for="group in preview.groups.filter(item => item.unknown || item.count > 0)" :key="group.key" :open="group.key === 'preserved_repositories'" class="training-project-delete-dialog__scope">
              <summary>{{ t('training_core.projectDelete.preview.groups.' + group.key, group.key) }} ({{ group.unknown ? t('training_core.projectDelete.preview.unknown', '暂无法确认') : group.count }})</summary>
              <ul v-if="!group.unknown"><li v-for="item in group.items" :key="item.id">{{ item.name }}</li></ul>
              <p v-if="!group.unknown && group.remaining">{{ t('training_core.projectDelete.preview.remaining', '另有 {count} 项', { count: group.remaining }) }}</p>
            </details>
            <p v-if="!preview.groups.some(group => group.unknown || group.count > 0)">{{ t('training_core.projectDelete.preview.empty', '无关联资源') }}</p>
            <h3>{{ t('training_core.projectDelete.preview.storage', '预计释放存储额度') }}</h3>
            <dl>
              <dt>{{ t('training_core.projectDelete.preview.logical', '预计可释放已用额度') }}</dt><dd>{{ preview.storage.scope_confirmed === false ? t('training_core.projectDelete.preview.unknown', '暂无法确认') : formatSize(preview.storage.logical_bytes) }}</dd>
              <dt>{{ t('training_core.projectDelete.preview.reserved', '预留额度') }}</dt><dd>{{ formatSize(preview.storage.reserved_bytes) }}</dd>
              <dt>{{ t('training_core.projectDelete.preview.allocated', '已分配额度') }}</dt><dd>{{ formatSize(preview.storage.allocated_bytes) }}</dd>
              <template v-if="Number(preview.storage.unallocated_usage_bytes || 0) > 0"><dt>{{ t('training_core.projectDelete.preview.unallocated', '未分配账本用量') }}</dt><dd>{{ formatSize(preview.storage.unallocated_usage_bytes) }}</dd></template>
              <template v-if="Number(preview.storage.uncertain_usage_bytes || 0) > 0"><dt>{{ t('training_core.projectDelete.preview.uncertain', '尚无法确认可释放的用量') }}</dt><dd>{{ formatSize(preview.storage.uncertain_usage_bytes) }}</dd></template>
              <template v-if="preview.storage.observed_physical_bytes !== null"><dt>{{ t('training_core.projectDelete.preview.physical', '已观测物理占用') }}</dt><dd>{{ formatSize(preview.storage.observed_physical_bytes) }}</dd></template>
            </dl>
            <p>{{ t('training_core.projectDelete.preview.retained', '外部和跨项目共享资源保留；实际物理释放量取决于共享关系和回收结果。') }}</p>
          </section>
          <v-alert v-if="preview.blockers.length" type="warning" variant="tonal" density="compact">
            <p>{{ t('training_core.projectDelete.preview.blocked', '以下情况需要处理后才能提交') }}</p>
            <ul><li v-for="blocker in preview.blockers" :key="blocker">{{ blocker }}</li></ul>
          </v-alert>
        </template>
        <v-alert v-if="result" :type="resultAlertType" variant="tonal" density="comfortable" class="training-project-delete-dialog__result">
          <template #prepend><v-icon :icon="resultIcon" /></template>
          <div><strong>{{ resultTitle }}</strong><p>{{ resultDescription }}</p></div>
        </v-alert>
      </v-card-text>

      <v-divider />

      <v-card-actions class="training-project-delete-dialog__actions">
        <v-btn
          variant="outlined"
          :disabled="deleting && !canCloseInBackground"
          data-test="training-project-delete-cancel"
          @click="close"
        >
          {{ canCloseInBackground ? t('training_core.common.actions.close', '关闭') : t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          color="error"
          variant="flat"
          :loading="deleting"
          :disabled="deleting || result?.state === 'pending_approval' || previewLoading || !preview?.preview_token || preview.storage.scope_confirmed === false || Boolean(preview.blockers.length)"
          data-test="training-project-delete-submit"
          @click="confirm"
        >
          {{ t('training_core.projectDelete.actions.submit', '提交删除') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch, onBeforeUnmount } from 'vue'
import { useTrainingApi, trainingApiErrorMessage } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import type { ProjectDeletionPreview, ProjectDeletionSubmission } from './composables/useProjectDeletion.ts'
import { formatSize } from './composables/useFormatting.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'

interface DeleteResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
  reason?: string
}

const props = defineProps<{
  modelValue: boolean
  deleting: boolean
  projectName?: string
  projectId?: string
  previewRefresh?: number
  result?: DeleteResult | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'confirm', payload: ProjectDeletionSubmission): void
}>()

const { t } = useTrainingI18n()
const { apiCall } = useTrainingApi()
const preview = ref<ProjectDeletionPreview | null>(null)
const previewLoading = ref(false)
const previewError = ref('')
let readGeneration = 0
let controller: AbortController | null = null
let expires: ReturnType<typeof setTimeout> | undefined
async function loadPreview() {
  controller?.abort()
  clearTimeout(expires)
  const generation = ++readGeneration
  preview.value = null
  previewError.value = ''
  if (!props.modelValue || !props.projectId) { previewLoading.value = false; return }
  controller = new AbortController()
  previewLoading.value = true
  try {
    const value = await apiCall<ProjectDeletionPreview>(c => c.get<ProjectDeletionPreview>(trainingEndpoints.projects.deletePreview(props.projectId!), { signal: controller!.signal }), { silent: true })
    if (generation !== readGeneration) return
    if (!value || value.project_id !== props.projectId) throw new Error('Invalid deletion preview')
    preview.value = value
    if (value.preview_token && value.expires_in_seconds > 0) expires = setTimeout(() => {
      if (generation !== readGeneration) return
      preview.value = null
      previewError.value = t('training_core.projectDelete.preview.expired', '预检已过期，请重新预检并确认。')
    }, value.expires_in_seconds * 1000)
  } catch (error) {
    if (generation === readGeneration) previewError.value = trainingApiErrorMessage(error, t('training_core.projectDelete.preview.failed', '无法检查删除范围，请重试。'))
  } finally { if (generation === readGeneration) previewLoading.value = false }
}
watch(() => [props.modelValue, props.projectId, props.previewRefresh], () => { void loadPreview() }, { immediate: true })
onBeforeUnmount(() => { readGeneration++; controller?.abort(); clearTimeout(expires) })


const canCloseInBackground = computed(() => ['awaiting_execution', 'reclaiming'].includes(props.result?.state || ''))
const displayProjectName = computed(() => props.projectName?.trim() || t('training_core.projectDelete.defaultProjectName', '当前训练项目'))
const stateText = computed(() => {
  const state = props.result?.state || ''
  if (props.result?.deleted) return t('training_core.projectDelete.states.deleted', '已删除')
  if (state === 'pending_approval') return t('training_core.projectDelete.states.pendingApproval', '等待审批')
  if (state === 'pending_approval_unavailable') return t('training_core.projectDelete.states.approvalUnavailable', '审批暂不可用')
  if (state === 'reclaiming') return t('training_core.projectDelete.states.reclaiming', '正在回收项目资源')
  if (state === 'awaiting_execution') return t('training_core.projectDelete.states.awaitingExecution', '已批准，等待执行')
  if (state === 'approved') return t('training_core.projectDelete.states.approved', '审批已通过')
  if (state === 'denied') return t('training_core.projectDelete.states.denied', '审批已拒绝')
  if (state === 'failed') return t('training_core.projectDelete.states.failed', '无法删除')
  if (state === 'expired') return t('training_core.projectDelete.states.expired', '确认已失效')
  return state
    ? t('training_core.projectDelete.states.unknown', '未知状态')
    : t('training_core.projectDelete.states.submitted', '已提交')
})
const resultAlertType = computed(() => {
  if (props.result?.deleted) return 'success'
  if (props.result?.state === 'failed') return 'error'
  if (['expired', 'pending_approval_unavailable'].includes(props.result?.state || '')) return 'warning'
  return 'info'
})
const resultIcon = computed(() => {
  if (props.result?.deleted) return 'mdi-check-circle-outline'
  if (['failed', 'pending_approval_unavailable'].includes(props.result?.state || '')) return 'mdi-alert-circle-outline'
  return 'mdi-progress-clock'
})
const resultTitle = computed(() => t('training_core.projectDelete.result.title', '审批结果状态：{state}', { state: stateText.value }))
const resultDescription = computed(() => {
  if (props.result?.state === 'reclaiming') return t('training_core.projectDelete.result.reclaimingDescription', '正在安全回收工作区、存储和专属托管仓库。完成后自动删除项目。')
  if (props.result?.state === 'expired') {
    return t('training_core.projectDelete.result.expiredDescription', '请重新提交删除申请。')
  }
  if (props.result?.state === 'pending_approval_unavailable') {
    return t('training_core.modelRegistry.errors.approvalUnavailable', '审批服务暂不可用，请稍后重试')
  }
  const reason = props.result?.reason ? String(props.result.reason).trim() : ''
  if (props.result?.state === 'failed') return reason || t('training_core.projectDelete.result.failedDescription', '请检查运行中的任务、数据集导入及未清理的工作区后重试。')
  return reason || t('training_core.projectDelete.result.defaultDescription', '删除请求已提交，请等待审批结果。')
})

/** 同步 v-dialog 的开关状态，删除中禁止外部关闭。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && props.deleting && !canCloseInBackground.value) return
  emit('update:modelValue', value)
}

/** 关闭删除确认弹窗，删除请求提交中保持当前状态。 */
function close(): void {
  if (props.deleting && !canCloseInBackground.value) return
  emit('update:modelValue', false)
}

/** 触发父组件执行真实删除审批提交。 */
function confirm(): void {
  const value = preview.value
  if (props.deleting || props.result?.state === 'pending_approval' || previewLoading.value || !value?.preview_token || value.storage.scope_confirmed === false || value.blockers.length) return
  emit('confirm', { preview_token: value.preview_token, ...(value.resume_approval_id ? { approval_token: 'retry-delete:' + value.resume_approval_id } : {}) })
}
</script>

<style scoped>
.training-project-delete-dialog {
  border-radius: 8px;
}

.training-project-delete-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 18px;
  overflow: visible;
  white-space: normal;
}

.training-project-delete-dialog__icon {
  flex: 0 0 28px;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  font-size: 16px;
  color: rgb(var(--v-theme-error));
  background: rgba(var(--v-theme-error), 0.12);
}

.training-project-delete-dialog__title {
  flex: 1 1 auto;
  min-width: 0;
}

.training-project-delete-dialog__close {
  flex: 0 0 auto;
  margin-inline-start: auto;
}

.training-project-delete-dialog__title h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  letter-spacing: 0;
}

.training-project-delete-dialog__title p {
  margin: 2px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  line-height: 1.35;
  overflow-wrap: anywhere;
  white-space: normal;
}

.training-project-delete-dialog__body {
  display: grid;
  gap: 14px;
  padding: 16px 18px;
}

.training-project-delete-dialog__warning {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 16px;
  align-items: start;
  color: rgb(var(--v-theme-error));
}

.training-project-delete-dialog__warning :deep(.v-icon) {
  margin-top: 2px;
  font-size: 32px;
}

.training-project-delete-dialog__warning p {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.82);
  font-size: 1rem;
  line-height: 1.7;
  overflow-wrap: anywhere;
}

.training-project-delete-dialog__preview h3 { font-size: 0.95rem; margin: 10px 0 6px; }
.training-project-delete-dialog__preview dl { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 6px 12px; font-size: 0.875rem; }
.training-project-delete-dialog__preview dd { margin: 0; font-variant-numeric: tabular-nums; }
.training-project-delete-dialog__scope ul { padding-inline-start: 24px; overflow-wrap: anywhere; }
.training-project-delete-dialog__scope {
  margin-top: 8px;
  color: rgb(var(--v-theme-primary));
  font-size: 0.875rem;
}

.training-project-delete-dialog__scope summary {
  cursor: pointer;
}

.training-project-delete-dialog__scope p {
  font-size: 0.875rem;
  margin-top: 4px;
}

.training-project-delete-dialog__field {
  display: grid;
  gap: 8px;
}

.training-project-delete-dialog__field span {
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 0.875rem;
  font-weight: 600;
  line-height: 1.35;
}

.training-project-delete-dialog__field strong {
  display: block;
  min-height: 48px;
  padding: 12px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 1rem;
  font-weight: 600;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.training-project-delete-dialog__result :deep(.v-alert__content) {
  min-width: 0;
}

.training-project-delete-dialog__result strong {
  display: block;
  margin-bottom: 4px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.95rem;
  line-height: 1.35;
}

.training-project-delete-dialog__result p {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.66);
  font-size: 0.875rem;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.training-project-delete-dialog__actions {
  justify-content: flex-end;
  gap: 8px;
  min-height: 48px;
  padding: 10px 18px;
}

@media (max-width: 600px) {
  .training-project-delete-dialog__header {
    padding: 20px 20px 16px;
  }

  .training-project-delete-dialog__body {
    gap: 20px;
    padding: 20px;
  }

  .training-project-delete-dialog__actions {
    flex-direction: column-reverse;
    padding: 16px 20px 20px;
  }

  .training-project-delete-dialog__actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
