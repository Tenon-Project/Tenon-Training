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
          :disabled="deleting"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="training-project-delete-close"
          @click="close"
        />
      </v-card-title>

      <v-divider />

      <v-card-text class="training-project-delete-dialog__body">
        <div class="training-project-delete-dialog__warning">
          <v-icon icon="mdi-alert" />
          <p>{{ t('training_core.projectDelete.warning', '删除后将同时清理关联的实验、数据集和环境，需审批后生效。') }}</p>
        </div>

        <div class="training-project-delete-dialog__field">
          <span>{{ t('training_core.projectDelete.fields.project', '项目') }}</span>
          <strong data-test="training-project-delete-name">{{ displayProjectName }}</strong>
        </div>

        <v-alert
          :type="result ? resultAlertType : 'info'"
          variant="tonal"
          density="comfortable"
          class="training-project-delete-dialog__result"
        >
          <template #prepend>
            <v-icon :icon="result ? resultIcon : 'mdi-information-outline'" />
          </template>
          <div>
            <strong>{{ result ? resultTitle : t('training_core.projectDelete.result.pendingTitle', '审批结果状态') }}</strong>
            <p>{{ result ? resultDescription : t('training_core.projectDelete.result.pendingDescription', '当前审批状态将在提交后更新。') }}</p>
          </div>
        </v-alert>
      </v-card-text>

      <v-divider />

      <v-card-actions class="training-project-delete-dialog__actions">
        <v-btn
          variant="outlined"
          :disabled="deleting"
          data-test="training-project-delete-cancel"
          @click="close"
        >
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          color="error"
          variant="flat"
          :loading="deleting"
          :disabled="deleting"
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
import { computed } from 'vue'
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
  result?: DeleteResult | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'confirm'): void
}>()

const { t } = useTrainingI18n()

const displayProjectName = computed(() => props.projectName?.trim() || t('training_core.projectDelete.defaultProjectName', '当前训练项目'))
const stateText = computed(() => {
  const state = props.result?.state || ''
  if (props.result?.deleted) return t('training_core.projectDelete.states.deleted', '已删除')
  if (state === 'pending_approval') return t('training_core.projectDelete.states.pendingApproval', '等待审批')
  if (state === 'pending_approval_unavailable') return t('training_core.projectDelete.states.approvalUnavailable', '审批暂不可用')
  if (state === 'approved') return t('training_core.projectDelete.states.approved', '审批已通过')
  if (state === 'denied') return t('training_core.projectDelete.states.denied', '审批已拒绝')
  if (state === 'expired') return t('training_core.projectDelete.states.expired', '确认已失效')
  return state
    ? t('training_core.projectDelete.states.unknown', '未知状态')
    : t('training_core.projectDelete.states.submitted', '已提交')
})
const resultAlertType = computed(() => {
  if (props.result?.deleted) return 'success'
  if (['expired', 'pending_approval_unavailable'].includes(props.result?.state || '')) return 'warning'
  return 'info'
})
const resultIcon = computed(() => {
  if (props.result?.deleted) return 'mdi-check-circle-outline'
  if (props.result?.state === 'pending_approval_unavailable') return 'mdi-alert-circle-outline'
  return 'mdi-progress-clock'
})
const resultTitle = computed(() => t('training_core.projectDelete.result.title', '审批结果状态：{state}', { state: stateText.value }))
const resultDescription = computed(() => {
  if (props.result?.state === 'expired') {
    return t('training_core.projectDelete.result.expiredDescription', '请重新提交删除申请。')
  }
  if (props.result?.state === 'pending_approval_unavailable') {
    return t('training_core.modelRegistry.errors.approvalUnavailable', '审批服务暂不可用，请稍后重试')
  }
  const reason = props.result?.reason ? String(props.result.reason).trim() : ''
  return reason || t('training_core.projectDelete.result.defaultDescription', '删除请求已提交，请等待审批结果。')
})

/** 同步 v-dialog 的开关状态，删除中禁止外部关闭。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && props.deleting) return
  emit('update:modelValue', value)
}

/** 关闭删除确认弹窗，删除请求提交中保持当前状态。 */
function close(): void {
  if (props.deleting) return
  emit('update:modelValue', false)
}

/** 触发父组件执行真实删除审批提交。 */
function confirm(): void {
  if (props.deleting) return
  emit('confirm')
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
