<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'

export interface WorkspacePolicyWorkspace {
  id: string
  name: string
  state: string
  version: number
  idle_timeout_seconds?: number
  max_runtime_seconds?: number
  owner_user_id: number
  owner_name?: string
  owner_email?: string
  project_name: string
}

export interface WorkspacePolicySubmit {
  idleTimeoutMinutes: number
  maxRuntimeMinutes: number
  reason: string
}

type PolicyUnit = 'minutes' | 'hours'

const props = defineProps<{
  modelValue: boolean
  workspace: WorkspacePolicyWorkspace | null
  templateLabel: string
  policyName: string
  stateLabel: string
  stateColor: string
  loading: boolean
  error?: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
  (e: 'submit', value: WorkspacePolicySubmit): void
}>()

const { t } = useWorkspaceI18n()
const IDLE_MIN_MINUTES = 5
const IDLE_MAX_MINUTES = 1440
const MAX_RUN_MIN_MINUTES = 30
const MAX_RUN_MAX_MINUTES = 4320
const STANDARD_IDLE_MINUTES = 30
const STANDARD_MAX_RUN_MINUTES = 720

const idleValue = ref<number>(STANDARD_IDLE_MINUTES)
const idleUnit = ref<PolicyUnit>('minutes')
const maxValue = ref<number>(720)
const maxUnit = ref<PolicyUnit>('minutes')
const reason = ref('')
const attempted = ref(false)

const unitItems = computed(() => [
  { value: 'minutes', title: t('training_workspace.policy.unit.minutes', '分钟') },
  { value: 'hours', title: t('training_workspace.policy.unit.hours', '小时') },
])

function toMinutes(value: number, unit: PolicyUnit): number {
  return unit === 'hours' ? value * 60 : value
}

const idleMinutes = computed(() => toMinutes(idleValue.value, idleUnit.value))
const maxMinutes = computed(() => toMinutes(maxValue.value, maxUnit.value))

function limitError(value: number, minutes: number, min: number, max: number, requiredKey: string, rangeKey: string, requiredFallback: string, rangeFallback: string): string {
  if (!Number.isFinite(value) || value <= 0 || !Number.isSafeInteger(minutes)) {
    return t(requiredKey, requiredFallback)
  }
  if (minutes < min || minutes > max) {
    return t(rangeKey, rangeFallback)
  }
  return ''
}

const idleError = computed(() => limitError(
  idleValue.value,
  idleMinutes.value,
  IDLE_MIN_MINUTES,
  IDLE_MAX_MINUTES,
  'training_workspace.policy.errors.idleTimeoutRequired',
  'training_workspace.policy.errors.idleTimeoutRange',
  '请填写空闲超时',
  '空闲超时需在 5–1440 分钟之间',
))

const maxError = computed(() => limitError(
  maxValue.value,
  maxMinutes.value,
  MAX_RUN_MIN_MINUTES,
  MAX_RUN_MAX_MINUTES,
  'training_workspace.policy.errors.maxRuntimeRequired',
  'training_workspace.policy.errors.maxRuntimeRange',
  '请填写最长运行时长',
  '最长运行时长需在 30–4320 分钟之间',
))

const trimmedReason = computed(() => reason.value.trim())
const reasonError = computed(() => {
  if (!trimmedReason.value) return t('training_workspace.policy.errors.reasonRequired', '请填写调整原因')
  if (trimmedReason.value.length < 10) return t('training_workspace.policy.errors.reasonTooShort', '调整原因至少 10 个字')
  if (trimmedReason.value.length > 200) return t('training_workspace.policy.errors.reasonTooLong', '调整原因不能超过 200 字')
  return ''
})

const showIdleError = computed(() => Boolean(idleError.value))
const showMaxError = computed(() => Boolean(maxError.value))
const showReasonError = computed(() => (attempted.value || Boolean(reason.value)) && Boolean(reasonError.value))

const noChange = computed(() => {
  const workspace = props.workspace
  if (!workspace) return true
  const idleMatches = workspace.idle_timeout_seconds == null || idleMinutes.value * 60 === workspace.idle_timeout_seconds
  const maxMatches = workspace.max_runtime_seconds == null || maxMinutes.value * 60 === workspace.max_runtime_seconds
  return idleMatches && maxMatches
})

const targetPolicyLabel = computed(() => {
  if (noChange.value) return props.policyName
  const isStandard = idleMinutes.value === STANDARD_IDLE_MINUTES && maxMinutes.value === STANDARD_MAX_RUN_MINUTES
  return isStandard
    ? t('training_workspace.manager.policy.standard', '标准策略')
    : t('training_workspace.policy.targetChip', '自定义策略')
})

function formatPolicyDuration(seconds?: number): string {
  if (seconds == null || !Number.isSafeInteger(seconds) || seconds <= 0) {
    return t('training_workspace.manager.noValue', '暂无')
  }
  const minutes = seconds / 60
  if (minutes < 60) {
    const amount = Number.isInteger(minutes) ? minutes : Number(minutes.toFixed(1))
    return t('training_workspace.runtime_status.duration.minutes', '{value} 分钟', { value: amount })
  }
  const hours = minutes / 60
  const amount = Number.isInteger(hours) ? hours : Number(hours.toFixed(1))
  return t('training_workspace.runtime_status.duration.hours', '{value} 小时', { value: amount })
}

const currentIdleText = computed(() => formatPolicyDuration(props.workspace?.idle_timeout_seconds))
const currentMaxText = computed(() => formatPolicyDuration(props.workspace?.max_runtime_seconds))

const ownerName = computed(() => {
  const workspace = props.workspace
  if (!workspace) return ''
  if (workspace.owner_name) return workspace.owner_name
  return t('training_workspace.manager.table.ownerFallback', '未知用户')
})

const ownerEmail = computed(() => props.workspace?.owner_email || t('training_workspace.manager.table.emailFallback', '—'))

function initForm() {
  const workspace = props.workspace
  const idleSeconds = workspace?.idle_timeout_seconds
  const maxSeconds = workspace?.max_runtime_seconds
  if (idleSeconds != null && Number.isSafeInteger(idleSeconds) && idleSeconds % 60 === 0 && idleSeconds > 0) {
    idleValue.value = idleSeconds / 60
  } else {
    idleValue.value = STANDARD_IDLE_MINUTES
  }
  idleUnit.value = 'minutes'
  if (maxSeconds != null && Number.isSafeInteger(maxSeconds) && maxSeconds % 60 === 0 && maxSeconds > 0) {
    maxValue.value = maxSeconds / 60
  } else {
    maxValue.value = 720
  }
  maxUnit.value = 'minutes'
  reason.value = ''
  attempted.value = false
}

watch(
  () => [props.modelValue, props.workspace?.id],
  ([open]) => {
    if (open) initForm()
  },
  { immediate: true },
)

function close() {
  emit('update:modelValue', false)
}

function submit() {
  attempted.value = true
  if (props.loading || !props.workspace || idleError.value || maxError.value || reasonError.value || noChange.value) return
  emit('submit', {
    idleTimeoutMinutes: idleMinutes.value,
    maxRuntimeMinutes: maxMinutes.value,
    reason: trimmedReason.value,
  })
}
</script>

<template>
  <v-dialog :model-value="modelValue" :persistent="loading" max-width="720" @update:model-value="emit('update:modelValue', $event)">
    <v-card v-if="workspace" class="policy-dialog__card">
      <v-card-title class="policy-dialog__title">
        <span>{{ t('training_workspace.policy.title', '调整会话运行策略') }}</span>
        <v-chip size="x-small" :color="stateColor" variant="tonal" class="ma-1">
          {{ stateLabel }}
        </v-chip>
        <v-spacer />
        <v-btn icon="mdi-close" size="small" variant="text" :disabled="loading" :aria-label="t('training_workspace.policy.closeAria', '关闭')" @click="close" />
      </v-card-title>
      <v-card-text>
        <div class="policy-dialog__section-title">{{ t('training_workspace.policy.sessionInfo', '会话信息') }}</div>
        <div class="mb-4 policy-dialog__session-card">
          <div class="d-flex flex-wrap policy-dialog__session-grid">
            <div class="policy-dialog__session-field">
              <div class="text-caption text-medium-emphasis">{{ t('training_workspace.policy.session.user', '用户') }}</div>
              <div class="d-flex align-center ga-1">
                <v-icon size="small" icon="mdi-account" class="text-medium-emphasis" />
                <span class="policy-dialog__session-value">{{ ownerName }}</span>
              </div>
              <div class="text-caption text-medium-emphasis policy-dialog__session-sub">{{ ownerEmail }}</div>
            </div>
            <div class="policy-dialog__session-field">
              <div class="text-caption text-medium-emphasis">{{ t('training_workspace.policy.session.project', '项目') }}</div>
              <div class="d-flex align-center ga-1">
                <v-icon size="small" icon="mdi-shield" class="text-medium-emphasis" />
                <span class="policy-dialog__session-value">{{ workspace.project_name }}</span>
              </div>
            </div>
            <div class="policy-dialog__session-field policy-dialog__session-policy">
              <div class="text-caption text-medium-emphasis">{{ t('training_workspace.policy.session.currentPolicy', '当前策略') }} → {{ t('training_workspace.policy.session.targetPolicy', '目标策略') }}</div>
              <div class="d-flex align-center ga-1">
                <v-chip size="small" variant="outlined">{{ policyName }}</v-chip>
                <v-icon size="small" icon="mdi-arrow-right" class="text-medium-emphasis" />
                <v-chip size="small" variant="outlined" :color="noChange ? 'default' : 'primary'">{{ targetPolicyLabel }}</v-chip>
              </div>
            </div>
          </div>
        </div>

        <div class="policy-dialog__section-title">{{ t('training_workspace.policy.configTitle', '策略配置') }}</div>
        <v-table density="compact" class="policy-dialog__config-table">
          <thead>
            <tr>
              <th>{{ t('training_workspace.policy.config.item', '策略项') }}</th>
              <th>{{ t('training_workspace.policy.config.current', '当前策略') }}</th>
              <th>{{ t('training_workspace.policy.config.target', '调整为') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>
                {{ t('training_workspace.policy.idleTimeoutLabel', '空闲超时') }}<span class="text-error ms-1" aria-hidden="true">*</span>
                <div class="text-caption text-medium-emphasis">{{ t('training_workspace.policy.idleTimeoutHint', '空闲达到该时长后自动休眠') }}</div>
              </td>
              <td :data-label="t('training_workspace.policy.config.current', '当前策略')">{{ currentIdleText }}</td>
              <td :data-label="t('training_workspace.policy.config.target', '调整为')">
                <div class="d-flex align-center ga-2">
                  <v-text-field
                    v-model.number="idleValue"
                    type="number"
                    density="compact"
                    variant="outlined"
                    hide-details="auto"
                    :aria-label="t('training_workspace.policy.idleTimeoutLabel', '空闲超时')"
                    min="1"
                    required
                    class="policy-dialog__number-field"
                    :error="showIdleError"
                    :error-messages="showIdleError ? [idleError] : undefined"
                  />
                  <v-select
                    v-model="idleUnit"
                    :items="unitItems"
                    item-title="title"
                    item-value="value"
                    density="compact"
                    variant="outlined"
                    hide-details
                    class="policy-dialog__unit-field"
                  />
                </div>
              </td>
            </tr>
            <tr>
              <td>
                {{ t('training_workspace.policy.maxRuntimeLabel', '最长运行时长') }}<span class="text-error ms-1" aria-hidden="true">*</span>
                <div class="text-caption text-medium-emphasis">{{ t('training_workspace.policy.maxRuntimeHint', '单次连续运行达到该时长后自动停止') }}</div>
              </td>
              <td :data-label="t('training_workspace.policy.config.current', '当前策略')">{{ currentMaxText }}</td>
              <td :data-label="t('training_workspace.policy.config.target', '调整为')">
                <div class="d-flex align-center ga-2">
                  <v-text-field
                    v-model.number="maxValue"
                    type="number"
                    density="compact"
                    variant="outlined"
                    hide-details="auto"
                    :aria-label="t('training_workspace.policy.maxRuntimeLabel', '最长运行时长')"
                    min="1"
                    required
                    class="policy-dialog__number-field"
                    :error="showMaxError"
                    :error-messages="showMaxError ? [maxError] : undefined"
                  />
                  <v-select
                    v-model="maxUnit"
                    :items="unitItems"
                    item-title="title"
                    item-value="value"
                    density="compact"
                    variant="outlined"
                    hide-details
                    class="policy-dialog__unit-field"
                  />
                </div>
              </td>
            </tr>
            <tr>
              <td>
                {{ t('training_workspace.policy.runtimeConfigLabel', '运行配置') }}
                <div class="text-caption text-medium-emphasis">{{ t('training_workspace.policy.runtimeConfigHint', '由运行时镜像发布流程管理，不支持在此修改') }}</div>
              </td>
              <td :data-label="t('training_workspace.policy.config.current', '当前策略')">{{ templateLabel }}</td>
              <td :data-label="t('training_workspace.policy.config.target', '调整为')">
                <span class="text-medium-emphasis">{{ templateLabel }}</span>
              </td>
            </tr>
          </tbody>
        </v-table>

        <div class="policy-dialog__section-title policy-dialog__reason-title">
          {{ t('training_workspace.policy.reasonTitle', '调整原因') }}<span class="text-error">*</span>
        </div>
        <v-textarea
          v-model="reason"
          rows="3"
          auto-grow
          variant="outlined"
          density="compact"
          counter
          :maxlength="200"
          :placeholder="t('training_workspace.policy.reasonPlaceholder', '请说明调整原因（必填，至少 10 个字）')"
          :aria-label="t('training_workspace.policy.reasonTitle', '调整原因')"
          :error="showReasonError"
          :error-messages="showReasonError ? [reasonError] : undefined"
        />
      </v-card-text>
      <v-alert v-if="error" type="error" variant="tonal" density="compact" class="mx-4 mb-2 policy-dialog__error" role="alert">{{ error }}</v-alert>
      <v-card-actions class="policy-dialog__footer">
        <v-btn variant="outlined" :disabled="loading" @click="close">
          {{ t('training_workspace.policy.cancel', '取消') }}
        </v-btn>
        <v-spacer />
        <v-btn color="primary" :loading="loading" :disabled="loading || !workspace || noChange" @click="submit">
          {{ t('training_workspace.policy.confirm', '应用策略调整') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.policy-dialog__card { display: flex; flex-direction: column; max-height: 100%; }
.policy-dialog__card :deep(.v-card-text) { min-height: 0; overflow-y: auto; }
.policy-dialog__title { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 8px; white-space: normal; flex-shrink: 0; }
.policy-dialog__title :deep(.v-chip),
.policy-dialog__title :deep(.v-btn) { flex: 0 0 auto; }
.policy-dialog__section-title { font-weight: 600; margin: 4px 0 10px; }
.policy-dialog__reason-title { margin-top: 18px; }
.policy-dialog__session-card { padding: 14px 16px; border: 0; border-radius: var(--sm-radius, 8px); background: var(--sm-panel-soft, rgba(var(--v-theme-on-surface), 0.035)); }
.policy-dialog__session-grid { gap: 12px 28px; }
.policy-dialog__session-field { min-width: 160px; flex: 1 1 160px; }
.policy-dialog__session-policy { flex: 1.4 1 220px; }
.policy-dialog__session-value { font-size: .9rem; }
.policy-dialog__session-sub { margin-top: 2px; }
.policy-dialog__config-table td { vertical-align: top; }
.policy-dialog__number-field { max-width: 130px; }
.policy-dialog__unit-field { max-width: 120px; min-width: 120px; }
.policy-dialog__footer { padding-top: 8px; flex-shrink: 0; }
.policy-dialog__error { flex-shrink: 0; }
@media (max-width: 599px) {
  .policy-dialog__title { font-size: 1rem; }
  .policy-dialog__title > span { flex: 1; min-width: 0; }
  .policy-dialog__title :deep(.v-spacer) { display: none; }
  .policy-dialog__config-table :deep(thead) { display: none; }
  .policy-dialog__config-table :deep(table),
  .policy-dialog__config-table :deep(tbody),
  .policy-dialog__config-table :deep(tr) { display: block; width: 100%; }
  .policy-dialog__config-table :deep(tr) { padding: 12px 0; border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
  .policy-dialog__config-table :deep(.v-table__wrapper > table > tbody > tr > td) { display: block; height: auto; padding: 6px 0; border: 0; overflow-wrap: anywhere; }
  .policy-dialog__config-table :deep(td[data-label])::before { content: attr(data-label); display: block; font-size: .75rem; opacity: var(--v-medium-emphasis-opacity); margin-bottom: 4px; }
  .policy-dialog__number-field { flex: 1; min-width: 0; max-width: none; }
  .policy-dialog__unit-field { flex: 0 0 140px; min-width: 140px; max-width: 140px; }
  .policy-dialog__session-field,
  .policy-dialog__session-policy { min-width: 0; flex-basis: 100%; overflow-wrap: anywhere; }
}
</style>
