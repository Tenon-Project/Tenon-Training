<template>
  <v-card class="training-pool-config" variant="outlined">
    <v-card-text class="training-pool-config__content">
      <header class="training-pool-config__header">
        <v-icon class="training-pool-config__icon" icon="mdi-database-outline" />
        <div class="training-pool-config__title-block">
          <h2>{{ t('training_core.projectPool.title', '资源池配置') }}</h2>
          <p v-if="budgetSourceText">
            {{ t('training_core.projectPool.budgetSource', '资源额度归属：{source}', { source: budgetSourceText }) }}
          </p>
        </div>
      </header>

      <v-alert
        v-if="project?.over_committed"
        type="error"
        variant="tonal"
        class="training-pool-config__alert"
      >
        <strong>{{ t('training_core.projectPool.alerts.overCommittedTitle', '项目池已超额') }}</strong>：
        {{ t('training_core.projectPool.alerts.overCommittedBody', '已用 + 预留超过总额度，当前无法提交新任务；运行中任务不受影响。建议提高额度或等待运行中任务结束。') }}
      </v-alert>

      <v-alert
        v-if="preview && preview.would_be_rejected"
        type="error"
        variant="tonal"
        class="training-pool-config__alert"
      >
        {{ t(
          'training_core.projectPool.alerts.rejected',
          '新配额低于已使用 + 预留中额度，后端会拒绝保存。请将配额调至至少 {minimum} GPU·h。',
          { minimum: formatHours(preview.minimum_safe_pool_total_gpu_hours) },
        ) }}
      </v-alert>
      <v-alert
        v-else-if="overCommitWarningText"
        type="warning"
        variant="tonal"
        class="training-pool-config__alert"
      >
        {{ overCommitWarningText }}
      </v-alert>
      <v-alert
        v-else-if="overCommitCleared"
        type="success"
        variant="tonal"
        class="training-pool-config__alert"
      >
        {{ t('training_core.projectPool.alerts.cleared', '新配额可覆盖已用 + 预留，将解除超额状态。') }}
      </v-alert>

      <div class="training-pool-config__metrics" :aria-label="t('training_core.projectPool.metrics.ariaLabel', '资源池用量')">
        <div>
          <strong>{{ formatHours(project?.pool_used_gpu_hours) }}</strong>
          <span>{{ t('training_core.projectPool.metrics.used', '已使用') }}</span>
        </div>
        <div>
          <strong>{{ formatHours(project?.pool_reserved_gpu_hours) }}</strong>
          <span>{{ t('training_core.projectPool.metrics.reserved', '预留中') }}</span>
        </div>
        <div>
          <strong>{{ formatHours(project?.pool_remaining_gpu_hours) }}</strong>
          <span>{{ t('training_core.projectPool.metrics.remaining', '剩余') }}</span>
        </div>
      </div>

      <div v-if="!readOnly" class="training-pool-config__field">
        <label for="training-pool-total-input">
          {{ t('training_core.projectPool.form.totalLabel', '池配额（GPU·小时）') }}<span aria-hidden="true">*</span>
        </label>
        <v-text-field
          id="training-pool-total-input"
          v-model="poolTotal"
          type="number"
          density="comfortable"
          variant="outlined"
          hide-details="auto"
          :disabled="saving"
          :error="Boolean(validationMessage)"
          :error-messages="validationMessage"
          data-test="training-pool-total-input"
          @update:model-value="onInput"
        />
        <p class="training-pool-config__hint">{{ hint }}</p>
      </div>

      <v-divider v-if="!readOnly" />

      <div v-if="!readOnly" class="training-pool-config__actions">
        <v-btn variant="text" @click="openTransfer">
          {{ t('training_core.projectPool.transfer.title', '转移额度归属') }}
        </v-btn>
        <v-btn
          variant="outlined"
          :disabled="!isDirty || saving"
          data-test="training-pool-reset"
          @click="reset"
        >
          {{ t('training_core.projectPool.actions.reset', '重置') }}
        </v-btn>
        <v-btn
          color="primary"
          :loading="saving"
          :disabled="!isDirty || !isValid || !canSave || saving"
          data-test="training-pool-save"
          @click="confirmDialog = true"
        >
          {{ t('training_core.common.actions.save', '保存') }}
        </v-btn>
      </div>
      <v-alert v-if="pendingTransferId" type="info" variant="tonal">
        {{ t('training_core.projectPool.transfer.pending', '转移申请已提交，等待审批或确认。') }}
        <v-btn
          variant="text"
          :to="{ name: 'guardCenter' }"
        >
          {{ t('training_core.projectPool.transfer.view', '查看审批记录') }}
        </v-btn>
      </v-alert>
    </v-card-text>

    <v-dialog v-if="!readOnly" v-model="confirmDialog" max-width="480">
      <v-card>
        <v-card-title>{{ t('training_core.projectPool.confirm.title', '确认调整配额') }}</v-card-title>
        <v-card-text>
          <p>
            {{ t('training_core.projectPool.confirm.previous', '原配额') }}:
            <code>{{ originalTotal || t('training_core.projectPool.confirm.unlimited', '无限制') }} GPU·h</code>
          </p>
          <p>
            {{ t('training_core.projectPool.confirm.next', '新配额') }}:
            <code>{{ poolTotal || t('training_core.projectPool.confirm.unlimited', '无限制') }} GPU·h</code>
          </p>
          <p v-if="preview" class="text-body-2 mt-2">
            {{ t('training_core.projectPool.metrics.reserved', '预留中') }}:
            <code>{{ formatHours(preview.pool_reserved_gpu_hours) }} GPU·h</code> ｜
            {{ t('training_core.projectPool.metrics.used', '已使用') }}:
            <code>{{ formatHours(preview.pool_used_gpu_hours) }} GPU·h</code>
          </p>
          <v-alert
            v-if="preview && preview.would_be_rejected"
            type="error"
            variant="tonal"
            density="compact"
            class="mt-2"
          >
            {{ t(
              'training_core.projectPool.alerts.rejected',
              '新配额低于已使用 + 预留中额度，后端会拒绝保存。请将配额调至至少 {minimum} GPU·h。',
              { minimum: formatHours(preview.minimum_safe_pool_total_gpu_hours) },
            ) }}
          </v-alert>
          <v-alert
            v-else-if="preview && preview.will_be_over_committed"
            type="warning"
            variant="tonal"
            density="compact"
            class="mt-2"
          >
            {{ t('training_core.projectPool.alerts.willOverCommitShort', '此调整将触发超额标记') }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-btn
            variant="text"
            :disabled="saving"
            data-test="training-pool-cancel-confirm"
            @click="confirmDialog = false"
          >
            {{ t('training_core.common.actions.cancel', '取消') }}
          </v-btn>
          <v-spacer />
          <v-btn
            color="primary"
            :loading="saving"
            :disabled="saving"
            data-test="training-pool-confirm"
            @click="save"
          >
            {{ t('training_core.projectPool.actions.confirm', '确认') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog v-if="!readOnly" v-model="transferDialog" max-width="480" :persistent="transferring">
      <v-card>
        <v-card-title>{{ t('training_core.projectPool.transfer.title', '转移额度归属') }}</v-card-title>
        <v-card-text>
          <v-select
            v-model="transferTarget"
            :items="transferCandidates"
            :loading="loadingMembers"
            :disabled="transferring"
            :label="t('training_core.projectPool.transfer.member', '新额度归属成员')"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn :disabled="transferring" @click="transferDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" :loading="transferring" :disabled="!transferTarget || loadingMembers" @click="transferBudgetSource">
            {{ t('training_core.projectPool.transfer.submit', '提交转移申请') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-card>
</template>

<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'

type GpuHourInput = string | number | null | undefined

interface TrainingProjectPoolProject {
  id?: string | number | null
  budget_source_username?: string | null
  budget_source_user_id?: string | number | null
  over_committed?: boolean
  pool_total_gpu_hours?: GpuHourInput
  pool_used_gpu_hours?: GpuHourInput
  pool_reserved_gpu_hours?: GpuHourInput
  pool_remaining_gpu_hours?: GpuHourInput
}

interface ProjectPoolPreview {
  project_id: string
  previous_pool_total_gpu_hours: string
  new_pool_total_gpu_hours: string
  pool_used_gpu_hours: string
  pool_reserved_gpu_hours: string
  pool_committed_gpu_hours: string
  pool_remaining_after_gpu_hours: string
  current_over_committed: boolean
  will_be_over_committed: boolean
  budget_source_user_id: number
  user_pool_unlimited: boolean
  user_pool_remaining_gpu_hours: string | null
  inflight_reserved_gpu_hours: string
  would_affect_inflight_budget_consistency: boolean
  would_be_rejected: boolean
  minimum_safe_pool_total_gpu_hours: string
}

interface ProjectPoolUpdatePayload {
  pool_total_gpu_hours: string
}

const props = withDefaults(defineProps<{
  project: TrainingProjectPoolProject | null
  readOnly?: boolean
}>(), {
  readOnly: false,
})
const emit = defineEmits<{ (e: 'updated'): void }>()

const { apiCall, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()

const poolTotal = ref('0')
const originalTotal = ref('0')
const saving = ref(false)
const confirmDialog = ref(false)
const preview = ref<ProjectPoolPreview | null>(null)
let previewTimer: ReturnType<typeof setTimeout> | null = null
let previewRequest: AbortController | undefined
const transferDialog = ref(false)
const transferTarget = ref<number | null>(null)
const transferCandidates = ref<{ title: string; value: number }[]>([])
const loadingMembers = ref(false)
const transferring = ref(false)
const pendingTransferId = ref('')
let projectScope = 0
let memberRequest: AbortController | undefined
let transferIntent: { target: number; token: string } | undefined

async function openTransfer() {
  if (props.readOnly || !projectId.value || transferring.value) return
  memberRequest?.abort()
  const controller = new AbortController()
  memberRequest = controller
  transferTarget.value = null
  transferIntent = undefined
  transferCandidates.value = []
  transferDialog.value = true
  loadingMembers.value = true
  type Member = { user_id: number; username?: string; user?: { display_name?: string } }
  try {
    const response = await apiCall<{ list: Member[] }>(client => client.get(
      trainingEndpoints.projects.members(projectId.value), { signal: controller.signal },
    ))
    if (controller.signal.aborted) return
    transferCandidates.value = (response?.list ?? []).flatMap(member => {
      const title = member.user?.display_name || member.username
      return title && member.user_id !== Number(props.project?.budget_source_user_id)
        ? [{ title, value: member.user_id }]
        : []
    })
  } catch {
    if (!controller.signal.aborted) transferCandidates.value = []
  } finally {
    if (!controller.signal.aborted) loadingMembers.value = false
  }
}

async function transferBudgetSource() {
  const target = transferTarget.value
  if (transferring.value || !target || props.readOnly || !transferDialog.value || loadingMembers.value
    || !transferCandidates.value.some(member => member.value === target)) return
  const scope = projectScope
  if (transferIntent?.target !== target) {
    const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, '0')).join('')
    transferIntent = { target, token }
  }
  const approvalToken = transferIntent.token
  transferring.value = true
  try {
    const response = await apiCall<{ id?: string; state?: string; approval_id?: string }>(client => client.post(
      trainingEndpoints.projects.transferBudgetSource(projectId.value),
      { new_user_id: target, approval_token: approvalToken },
    ))
    if (scope !== projectScope || !response) return
    if (response.state === 'pending_approval' && response.approval_id) {
      pendingTransferId.value = response.approval_id
    } else if (response.id === projectId.value) {
      pendingTransferId.value = ''
      emit('updated')
    } else return
    transferDialog.value = false
  } catch {
    return
  } finally {
    if (scope === projectScope) transferring.value = false
  }
}

function clearProjectActions() {
  ++projectScope
  memberRequest?.abort()
  clearPreview()
  transferIntent = undefined
  transferTarget.value = null
  transferCandidates.value = []
  pendingTransferId.value = ''
  loadingMembers.value = false
  transferring.value = false
  saving.value = false
  transferDialog.value = false
  confirmDialog.value = false
}

onBeforeUnmount(clearProjectActions)

const projectId = computed(() => {
  const id = props.project?.id
  return id === undefined || id === null || id === '' ? '' : String(id)
})

watch([projectId, () => props.readOnly], clearProjectActions, { flush: 'sync' })

const budgetSourceText = computed(() => {
  if (props.project?.budget_source_username) return props.project.budget_source_username
  return props.project?.budget_source_user_id
    ? t('training_core.projectPool.budgetSourceAdmin', '管理员配置')
    : ''
})

const committedHours = computed(() => {
  return Number(props.project?.pool_used_gpu_hours || 0) + Number(props.project?.pool_reserved_gpu_hours || 0)
})

const isDirty = computed(() => String(poolTotal.value) !== String(originalTotal.value))
const validationMessage = computed(() => {
  if (poolTotal.value === '') return t('training_core.projectPool.validation.required', '配额必填')
  if (Number(poolTotal.value) < 0) return t('training_core.projectPool.validation.nonNegative', '配额不能为负')
  return ''
})
const isValid = computed(() => !validationMessage.value)

const canSave = computed(() => {
  if (!preview.value) return true
  return !preview.value.would_be_rejected && !preview.value.would_affect_inflight_budget_consistency
})

const hint = computed(() => {
  if (committedHours.value > 0) {
    return t(
      'training_core.projectPool.hint.committed',
      '当前已用+预留：{hours} GPU·h',
      { hours: formatHours(committedHours.value) },
    )
  }
  return t('training_core.projectPool.hint.default', '调整项目可用 GPU 资源总量')
})

const overCommitCleared = computed(() => {
  return Boolean(preview.value?.current_over_committed && !preview.value?.will_be_over_committed)
})

const overCommitWarningText = computed(() => {
  if (preview.value?.will_be_over_committed && !preview.value.would_be_rejected) {
    return t(
      'training_core.projectPool.alerts.willOverCommit',
      '新配额低于已使用 + 预留（{hours} GPU·h），将使项目进入「超额」状态',
      { hours: formatHours(preview.value.pool_committed_gpu_hours) },
    )
  }
  if (
    poolTotal.value !== '' &&
    Number(poolTotal.value) >= 0 &&
    committedHours.value > 0 &&
    Number(poolTotal.value) < committedHours.value &&
    !preview.value?.would_affect_inflight_budget_consistency
  ) {
    return t(
      'training_core.projectPool.alerts.willOverCommit',
      '新配额低于已使用 + 预留（{hours} GPU·h），将使项目进入「超额」状态',
      { hours: formatHours(committedHours.value) },
    )
  }
  return ''
})

function formatHours(v: GpuHourInput): string {
  if (v === null || v === undefined || v === '') return '∞'
  const n = Number(v)
  if (Number.isNaN(n)) return String(v ?? '—')
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

function clearPreview() {
  if (previewTimer) clearTimeout(previewTimer)
  previewRequest?.abort()
  preview.value = null
}

function onInput() {
  clearPreview()
  if (!projectId.value || !isDirty.value || !isValid.value) {
    return
  }
  previewTimer = setTimeout(fetchPreview, 300)
}

async function fetchPreview() {
  const controller = new AbortController()
  previewRequest = controller
  try {
    const resp = await apiCall<ProjectPoolPreview>(c => c.post<ProjectPoolPreview>(
      trainingEndpoints.projects.poolPreview(projectId.value),
      { pool_total_gpu_hours: poolTotal.value },
      { signal: controller.signal },
    ), { silent: true })
    if (!controller.signal.aborted) preview.value = resp
  } catch {
    if (!controller.signal.aborted) preview.value = null
  }
}

watch(() => props.project, (p: TrainingProjectPoolProject | null) => {
  const v = (p?.pool_total_gpu_hours === null || p?.pool_total_gpu_hours === undefined)
    ? ''
    : String(p.pool_total_gpu_hours)
  poolTotal.value = v
  originalTotal.value = v
  clearPreview()
}, { immediate: true })

function reset() {
  poolTotal.value = originalTotal.value
  clearPreview()
}

async function save() {
  if (props.readOnly || !projectId.value || !confirmDialog.value || !isDirty.value || !canSave.value || !isValid.value || saving.value) return
  const scope = projectScope
  saving.value = true
  try {
    const payload: ProjectPoolUpdatePayload = {
      pool_total_gpu_hours: poolTotal.value,
    }
    const result = await apiCall<TrainingProjectPoolProject>(c => c.post<TrainingProjectPoolProject>(
      trainingEndpoints.projects.poolUpdate(projectId.value),
      payload,
    ))
    if (scope !== projectScope || String(result?.id) !== projectId.value) return
    originalTotal.value = payload.pool_total_gpu_hours
    showSuccess(t('training_core.projectPool.messages.updated', '配额已更新（已审计）'))
    confirmDialog.value = false
    clearPreview()
    emit('updated')
  } catch {
    /* API 组合器已统一展示错误，这里只负责恢复保存态。 */
  } finally {
    if (scope === projectScope) saving.value = false
  }
}
</script>

<style scoped>
.training-pool-config {
  border-radius: 8px;
}

.training-pool-config__content {
  display: grid;
  gap: 24px;
  padding: 24px;
}

.training-pool-config__header {
  display: flex;
  align-items: center;
  gap: 16px;
  min-width: 0;
}

.training-pool-config__icon {
  width: 48px;
  height: 48px;
  flex: 0 0 auto;
  border-radius: 8px;
  color: rgb(var(--v-theme-on-primary));
  background: rgb(var(--v-theme-primary));
}

.training-pool-config__title-block {
  min-width: 0;
}

.training-pool-config__title-block h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 1.35rem;
  font-weight: 700;
  line-height: 1.25;
  letter-spacing: 0;
}

.training-pool-config__title-block p {
  margin: 4px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-size: 0.875rem;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.training-pool-config__alert {
  margin: 0;
}

.training-pool-config__metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
}

.training-pool-config__metrics > div {
  min-width: 0;
  padding: 12px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.28);
}

.training-pool-config__metrics strong,
.training-pool-config__metrics span {
  display: block;
  min-width: 0;
  overflow-wrap: anywhere;
}

.training-pool-config__metrics strong {
  color: rgb(var(--v-theme-on-surface));
  font-size: 1rem;
  line-height: 1.4;
}

.training-pool-config__metrics span {
  margin-top: 4px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.82rem;
  line-height: 1.35;
}

.training-pool-config__field {
  display: grid;
  gap: 8px;
}

.training-pool-config__field label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 0.875rem;
  font-weight: 600;
  line-height: 1.35;
}

.training-pool-config__field label span {
  margin-left: 4px;
  color: rgb(var(--v-theme-error));
}

.training-pool-config__hint {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.82rem;
  line-height: 1.4;
}

.training-pool-config__actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

code {
  padding: 2px 6px;
  border-radius: 4px;
  background: rgba(var(--v-theme-surface-variant), 0.5);
  font-family: 'JetBrains Mono', 'Menlo', monospace;
}

@media (max-width: 720px) {
  .training-pool-config__content {
    gap: 20px;
    padding: 20px;
  }

  .training-pool-config__metrics {
    grid-template-columns: 1fr;
  }

  .training-pool-config__actions {
    flex-direction: column-reverse;
  }

  .training-pool-config__actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
