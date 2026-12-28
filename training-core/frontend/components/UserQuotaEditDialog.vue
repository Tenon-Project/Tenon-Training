<template>
  <v-dialog
    :model-value="modelValue"
    max-width="860"
    scrollable
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="user-quota-edit-dialog">
      <v-card-title class="user-quota-edit-dialog__title">
        <div class="d-flex align-center ga-2 min-w-0">
          <v-icon icon="mdi-tune-variant" size="20" color="primary" />
          <span class="text-truncate">{{ t('training_core.userQuota.edit.title', { user: userLabel || `#${userId}` }) }}</span>
        </div>
        <v-btn icon="mdi-close" variant="text" size="small" :disabled="saving" :aria-label="t('training_core.common.actions.close', '关闭')" @click="emit('update:modelValue', false)" />
      </v-card-title>

      <v-progress-linear v-if="loadingDetail || loadingSource" indeterminate color="primary" height="2" />

      <div v-if="formError" class="user-quota-edit-dialog__error-banner">
        <v-alert type="error" variant="tonal" density="compact" rounded="lg" closable @click:close="formError = ''">
          {{ formError }}
        </v-alert>
      </div>

      <v-card-text class="user-quota-edit-dialog__body">
        <div class="user-quota-edit-dialog__content">
          <div class="user-quota-edit-dialog__toolbar">
            <div class="user-quota-edit-dialog__presets">
              <span class="user-quota-edit-dialog__presets-label">{{ t('training_core.userQuota.batch.presetsTitle') }}</span>
              <v-btn
                size="small"
                rounded="lg"
                :variant="activePreset === 'basic' ? 'flat' : 'tonal'"
                color="primary"
                :disabled="saving"
                @click="applyPreset('basic')"
              >
                {{ t('training_core.userQuota.batch.presetBasic') }}
              </v-btn>
              <v-btn
                size="small"
                rounded="lg"
                :variant="activePreset === 'research' ? 'flat' : 'tonal'"
                color="primary"
                :disabled="saving"
                @click="applyPreset('research')"
              >
                {{ t('training_core.userQuota.batch.presetResearch') }}
              </v-btn>
              <v-btn
                size="small"
                rounded="lg"
                :variant="activePreset === 'unlimited' ? 'tonal' : 'outlined'"
                :color="activePreset === 'unlimited' ? 'primary' : undefined"
                :disabled="saving"
                @click="applyPreset('unlimited')"
              >
                {{ t('training_core.userQuota.batch.presetUnlimited') }}
              </v-btn>
            </div>
            <v-select
              v-if="copySourceOptions.length"
              v-model="copySourceUserId"
              :items="copySourceOptions"
              item-title="title"
              item-value="value"
              density="compact"
              variant="outlined"
              hide-details
              clearable
              :disabled="saving || loadingSource"
              :loading="loadingSource"
              :placeholder="t('training_core.userQuota.actions.copyFromUser')"
              :aria-label="t('training_core.userQuota.actions.copyFromUser')"
              class="user-quota-edit-dialog__copy-select"
              @update:model-value="loadFromSourceUser"
            />
          </div>

          <section class="user-quota-edit-dialog__section">
            <div class="user-quota-edit-dialog__section-head">
              <h3>{{ t('training_core.userQuota.edit.sectionMonthly') }}</h3>
              <v-switch
                v-model="draft.monthlyUnlimited"
                color="primary"
                density="compact"
                inset
                hide-details
                :label="t('training_core.userPools.edit.unlimited')"
              />
            </div>
            <v-alert v-if="!draft.monthlyUnlimited && committedGpuHours > 0" type="info" variant="tonal" density="compact" rounded="lg">
              {{ t('training_core.userQuota.edit.committedNotice', { used: formatQuotaDecimal(usedThisCycle), reserved: formatQuotaDecimal(reservedThisCycle), min: formatQuotaDecimal(committedGpuHours) }) }}
            </v-alert>
            <v-text-field
              v-if="!draft.monthlyUnlimited"
              v-model.trim="draft.monthlyLimitInput"
              type="number"
              min="0"
              step="0.5"
              variant="outlined"
              density="compact"
              hide-details="auto"
              :label="t('training_core.userPools.edit.monthlyQuota')"
              :suffix="t('training_core.userQuota.monthly.unitGpuHours')"
            />
          </section>

          <section class="user-quota-edit-dialog__section">
            <div class="user-quota-edit-dialog__section-head">
              <h3>{{ t('training_core.userQuota.edit.sectionConcurrency') }}</h3>
              <span class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.edit.blankUnlimitedHint') }}</span>
            </div>
            <div class="user-quota-edit-dialog__grid-2">
              <v-text-field
                v-model.trim="draft.gpuCardsLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userQuota.edit.gpuCardsLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
              <v-text-field
                v-model.trim="draft.runtimeInstancesLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userQuota.edit.runtimeInstancesLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
              <v-text-field
                v-model.trim="draft.trainingConcurrencyLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userQuota.edit.trainingConcurrencyLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
              <v-text-field
                v-model.trim="draft.workspaceConcurrencyLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userQuota.edit.workspaceConcurrencyLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
            </div>
          </section>

          <section class="user-quota-edit-dialog__section">
            <div class="user-quota-edit-dialog__section-head">
              <h3>{{ t('training_core.userQuota.edit.sectionHardware') }}</h3>
            </div>
            <div class="user-quota-edit-dialog__grid-2">
              <v-text-field
                v-model.trim="draft.cpuCoresLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userPools.edit.cpuCoresLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
              <v-text-field
                v-model.trim="draft.cpuModelInput"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userPools.edit.cpuModelLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
              <v-text-field
                v-model.trim="draft.memoryGbLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userPools.edit.memoryGbLimit')"
                :placeholder="t('training_core.userQuota.summary.unlimited')"
              />
              <v-text-field
                v-model.trim="draft.storageGbLimitInput"
                type="number"
                min="0"
                step="1"
                variant="outlined"
                density="compact"
                hide-details="auto"
                clearable
                :label="t('training_core.userPools.edit.storageGbLimit')"
                :placeholder="t('training_core.userPools.edit.storageGbLimitUnconfigured')"
              />
              <v-select
                v-model="draft.runnerKindLimitInput"
                class="user-quota-edit-dialog__span-full"
                :items="runnerOptions"
                item-title="title"
                item-value="value"
                variant="outlined"
                density="compact"
                hide-details="auto"
                :label="t('training_core.userPools.edit.runnerKindLimit')"
              />
            </div>
          </section>

          <section class="user-quota-edit-dialog__section">
            <div class="user-quota-edit-dialog__section-head">
              <h3>{{ t('training_core.userQuota.edit.sectionGranular') }}</h3>
            </div>

            <div class="user-quota-edit-dialog__subblock">
              <div class="user-quota-edit-dialog__subblock-head">
                <span class="font-weight-medium text-body-2">{{ t('training_core.userQuota.edit.gpuRules') }}</span>
                <div class="d-flex align-center ga-2 flex-wrap">
                  <v-btn v-if="inventoryGpus.length" size="x-small" rounded="lg" variant="tonal" color="primary" prepend-icon="mdi-import" @click="importInventoryGpus">
                    {{ t('training_core.userQuota.edit.importInventory') }}
                  </v-btn>
                  <v-btn size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-plus" @click="addGpuRule">
                    {{ t('training_core.userQuota.edit.addRule') }}
                  </v-btn>
                </div>
              </div>
              <div v-for="(row, index) in draft.gpuRuleRows" :key="`gpu-${index}`" class="user-quota-edit-dialog__rule-row user-quota-edit-dialog__rule-row--gpu">
                <v-text-field v-model.trim="row.vendor" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.headers.vendor')" :placeholder="t('training_core.userQuota.edit.vendorPlaceholder')" />
                <v-text-field v-model.trim="row.model" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.headers.model')" :placeholder="t('training_core.userQuota.edit.modelPlaceholder')" />
                <v-text-field v-model.trim="row.memoryGb" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.memoryGib')" />
                <v-text-field v-model.trim="row.limit" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.cardLimit')" />
                <v-btn icon="mdi-delete-outline" size="small" variant="text" color="error" :aria-label="t('training_core.common.actions.delete', '删除')" @click="draft.gpuRuleRows.splice(index, 1)" />
              </div>
            </div>

            <div class="user-quota-edit-dialog__subblock">
              <div class="user-quota-edit-dialog__subblock-head">
                <span class="font-weight-medium text-body-2">{{ t('training_core.userQuota.edit.runtimeRules') }}</span>
                <v-btn size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-plus" @click="addRuntimeRule">
                  {{ t('training_core.userQuota.edit.addRule') }}
                </v-btn>
              </div>
              <div v-for="(row, index) in draft.runtimeRuleRows" :key="`rt-${index}`" class="user-quota-edit-dialog__rule-row">
                <v-text-field v-model.trim="row.type" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.instanceType')" :placeholder="t('training_core.userQuota.edit.instanceTypePlaceholder')" />
                <v-text-field v-model.trim="row.limit" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.instanceLimit')" />
                <v-btn icon="mdi-delete-outline" size="small" variant="text" color="error" :aria-label="t('training_core.common.actions.delete', '删除')" @click="draft.runtimeRuleRows.splice(index, 1)" />
              </div>
            </div>

            <div class="user-quota-edit-dialog__subblock">
              <div class="user-quota-edit-dialog__subblock-head">
                <span class="font-weight-medium text-body-2">{{ t('training_core.userQuota.edit.storageRules') }}</span>
                <v-btn size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-plus" @click="addStorageRule">
                  {{ t('training_core.userQuota.edit.addRule') }}
                </v-btn>
              </div>
              <div v-for="(row, index) in draft.storageRuleRows" :key="`st-${index}`" class="user-quota-edit-dialog__rule-row">
                <v-select v-model="row.type" :items="storageTypeOptions" item-title="title" item-value="value" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.storageType')" />
                <v-text-field v-model.trim="row.quotaGib" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.quotaGib')" />
                <v-btn icon="mdi-delete-outline" size="small" variant="text" color="error" :aria-label="t('training_core.common.actions.delete', '删除')" @click="draft.storageRuleRows.splice(index, 1)" />
              </div>
            </div>
          </section>
        </div>
      </v-card-text>

      <v-card-actions class="user-quota-edit-dialog__actions">
        <v-spacer />
        <v-btn variant="text" rounded="lg" :disabled="saving" @click="emit('update:modelValue', false)">
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn color="primary" variant="flat" rounded="lg" :loading="saving" :disabled="saving || !userId" @click="save">
          {{ t('training_core.common.actions.save', '保存') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import {
  parseUserPoolDetail,
  type UserPoolItem,
  type UserPoolPolicyDetail,
} from '../composables/userPoolParsers.ts'
import {
  buildConcurrencyPayload,
  buildGranularPayload,
  buildHardwarePayload,
  buildMonthlyPayload,
  buildPresetQuotaDraft,
  createEmptyQuotaDraft,
  formatQuotaDecimal,
  hydrateQuotaDraft,
  mergeInventoryGpuDrafts,
  type QuotaPresetId,
  type UserQuotaDraft,
} from '../composables/userQuotaForm.ts'
import type { GpuQuotaRow } from '../composables/userQuotaParsers.ts'

const props = withDefaults(defineProps<{
  modelValue: boolean
  userId: number | null
  userLabel?: string
  initialDetail?: UserPoolPolicyDetail | null
  inventoryGpus?: GpuQuotaRow[]
  copySources?: UserPoolItem[]
}>(), {
  userLabel: '',
  initialDetail: null,
  inventoryGpus: () => [],
  copySources: () => [],
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  saved: [detail: UserPoolPolicyDetail]
}>()

const { apiCall, showSuccess, showInfo } = useTrainingApi()
const { t } = useTrainingI18n()

const loadingDetail = ref(false)
const loadingSource = ref(false)
const saving = ref(false)
const formError = ref('')
const activePreset = ref<QuotaPresetId | null>(null)
const copySourceUserId = ref<number | null>(null)
const draft = ref<UserQuotaDraft>(createEmptyQuotaDraft())
const usedThisCycle = ref(0)
const reservedThisCycle = ref(0)

const committedGpuHours = computed(() => usedThisCycle.value + reservedThisCycle.value)

const runnerOptions = computed(() => [
  { title: t('training_core.userPools.edit.runnerAny'), value: '' },
  { title: t('training_core.userPools.edit.runnerDocker'), value: 'docker' },
  { title: t('training_core.userPools.edit.runnerVenv'), value: 'venv' },
])

const storageTypeOptions = computed(() => [
  { title: t('training_core.userQuota.types.nodeLocal'), value: 'node_local' },
  { title: t('training_core.userQuota.types.shared'), value: 'shared' },
  { title: t('training_core.userQuota.types.workspace'), value: 'workspace' },
])

const copySourceOptions = computed(() => (
  props.copySources
    .filter(user => Number.isInteger(Number(user.user_id)) && Number(user.user_id) > 0 && Number(user.user_id) !== props.userId)
    .map(user => ({
      title: user.username ? `${user.username} (#${user.user_id})` : `#${user.user_id}`,
      value: Number(user.user_id),
    }))
))

function hydrateFromDetail(detail: UserPoolPolicyDetail | null): void {
  formError.value = ''
  activePreset.value = null
  draft.value = hydrateQuotaDraft(detail)
  usedThisCycle.value = detail ? Number(detail.used_this_cycle || 0) : 0
  reservedThisCycle.value = detail ? Number(detail.reserved_this_cycle || 0) : 0
}

function applyPreset(preset: QuotaPresetId): void {
  formError.value = ''
  activePreset.value = preset
  draft.value = buildPresetQuotaDraft(preset)
}

async function loadFromSourceUser(sourceUserId: number | null): Promise<void> {
  if (!sourceUserId) return
  loadingSource.value = true
  formError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.userPools.detail(sourceUserId)),
      { silent: true },
    )
    if (!response) return
    const detail = parseUserPoolDetail(response)
    draft.value = hydrateQuotaDraft(detail)
    const sourceName = detail.username || `#${sourceUserId}`
    showInfo(t('training_core.userQuota.batch.copyLoaded', { user: sourceName }))
  } catch (err: unknown) {
    formError.value = trainingApiErrorMessage(err, t('training_core.userPools.messages.operationFailed'))
  } finally {
    loadingSource.value = false
  }
}

async function fetchLatestDetail(userId: number): Promise<void> {
  loadingDetail.value = true
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.userPools.detail(userId)),
      { silent: true },
    )
    if (response) {
      hydrateFromDetail(parseUserPoolDetail(response))
    }
  } catch {
    /* 保留已传入的初始快照或默认值，避免详情接口短暂失败阻断编辑。 */
  } finally {
    loadingDetail.value = false
  }
}

watch(
  () => [props.modelValue, props.userId] as const,
  ([open, userId]) => {
    if (!open) return
    copySourceUserId.value = null
    hydrateFromDetail(props.initialDetail && props.initialDetail.user_id === userId ? props.initialDetail : null)
    if (userId) {
      void fetchLatestDetail(userId)
    }
  },
)

function addGpuRule(): void {
  draft.value.gpuRuleRows.push({ vendor: '', model: '', memoryGb: '', limit: '' })
}

function importInventoryGpus(): void {
  draft.value.gpuRuleRows = mergeInventoryGpuDrafts(draft.value.gpuRuleRows, props.inventoryGpus)
}

function addRuntimeRule(): void {
  draft.value.runtimeRuleRows.push({ type: '', limit: '' })
}

function addStorageRule(): void {
  const used = new Set(draft.value.storageRuleRows.map(item => item.type))
  const nextType = storageTypeOptions.value.find(option => !used.has(option.value))?.value || 'workspace'
  draft.value.storageRuleRows.push({ type: nextType, quotaGib: '' })
}

async function save(): Promise<void> {
  if (!props.userId || saving.value) return
  formError.value = ''
  let payload: Record<string, unknown>
  try {
    payload = {
      ...buildMonthlyPayload(draft.value, t, committedGpuHours.value),
      ...buildConcurrencyPayload(draft.value, t),
      ...buildHardwarePayload(draft.value, t),
      ...buildGranularPayload(draft.value, t),
    }
  } catch (err: unknown) {
    formError.value = err instanceof Error ? err.message : t('training_core.userPools.messages.invalidResourceLimit')
    return
  }

  saving.value = true
  try {
    const response = await apiCall<unknown>(
      client => client.post<unknown>(trainingEndpoints.userPools.update(props.userId as number), payload),
      { silent: true },
    )
    if (!response) return
    const updated = parseUserPoolDetail(response)
    showSuccess(t('training_core.userPools.messages.updated'))
    emit('saved', updated)
    emit('update:modelValue', false)
  } catch (err: unknown) {
    formError.value = trainingApiErrorMessage(err, t('training_core.userPools.messages.operationFailed'))
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.user-quota-edit-dialog {
  border-radius: 10px;
  overflow: hidden;
}

.user-quota-edit-dialog__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 50px;
  padding: 11px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.14);
  font-size: 15.5px;
  font-weight: 650;
}

.user-quota-edit-dialog__error-banner {
  flex: 0 0 auto;
  padding: 10px 18px 0;
}

.user-quota-edit-dialog__body {
  padding: 14px 18px 18px !important;
  overflow-y: auto;
}

.user-quota-edit-dialog__content {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.user-quota-edit-dialog__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: var(--sm-radius, 10px);
  background: rgba(var(--v-theme-on-surface), 0.025);
}

.user-quota-edit-dialog__presets {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.user-quota-edit-dialog__presets-label {
  font-size: 12.5px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.user-quota-edit-dialog__copy-select {
  flex: 0 1 230px;
  min-width: 190px;
  max-width: 260px;
}

.user-quota-edit-dialog__section {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 13px 15px;
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-radius: var(--sm-radius, 10px);
  background: rgba(var(--v-theme-on-surface), 0.015);
}

.user-quota-edit-dialog__section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.user-quota-edit-dialog__section-head h3 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.user-quota-edit-dialog__grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.user-quota-edit-dialog__span-full {
  grid-column: 1 / -1;
}

.user-quota-edit-dialog__subblock {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-on-surface), 0.02);
}

.user-quota-edit-dialog__subblock-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.user-quota-edit-dialog__rule-row {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr) auto;
  align-items: center;
  gap: 8px;
}

.user-quota-edit-dialog__rule-row--gpu {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.2fr) minmax(0, 0.8fr) minmax(0, 0.8fr) auto;
}

.user-quota-edit-dialog__actions {
  min-height: 50px;
  padding: 10px 18px;
  border-top: 1px solid rgba(var(--v-border-color), 0.14);
}

.user-quota-edit-dialog :deep(.v-field) {
  border-radius: 8px;
}

.min-w-0 {
  min-width: 0;
}

@media (max-width: 680px) {
  .user-quota-edit-dialog__copy-select {
    flex: 1 1 100%;
    max-width: none;
    width: 100%;
  }

  .user-quota-edit-dialog__grid-2,
  .user-quota-edit-dialog__rule-row,
  .user-quota-edit-dialog__rule-row--gpu {
    grid-template-columns: 1fr;
  }
}
</style>
