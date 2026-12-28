<template>
  <v-dialog
    :model-value="modelValue"
    max-width="880"
    scrollable
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="batch-user-quota-dialog">
      <v-card-title class="batch-user-quota-dialog__title">
        <div class="d-flex align-center ga-2 min-w-0">
          <v-icon icon="mdi-account-multiple-check-outline" size="20" color="primary" />
          <span class="text-truncate">{{ t('training_core.userQuota.batch.title', { count: userIds.length }) }}</span>
        </div>
        <v-btn icon="mdi-close" variant="text" size="small" :disabled="saving" :aria-label="t('training_core.userQuota.batch.close')" @click="emit('update:modelValue', false)" />
      </v-card-title>

      <v-card-text class="batch-user-quota-dialog__body">
        <v-alert type="info" variant="tonal" density="compact" icon="mdi-information-outline">
          {{ t('training_core.userQuota.batch.subtitle') }}
        </v-alert>

        <div class="batch-user-quota-dialog__toolbar">
          <div class="batch-user-quota-dialog__presets">
            <span class="text-caption font-weight-medium text-medium-emphasis">{{ t('training_core.userQuota.batch.presetsTitle') }}</span>
            <v-btn size="x-small" rounded="lg" variant="tonal" color="primary" :disabled="saving" @click="applyPreset('basic')">
              {{ t('training_core.userQuota.batch.presetBasic') }}
            </v-btn>
            <v-btn size="x-small" rounded="lg" variant="tonal" color="primary" :disabled="saving" @click="applyPreset('research')">
              {{ t('training_core.userQuota.batch.presetResearch') }}
            </v-btn>
            <v-btn size="x-small" rounded="lg" variant="outlined" :disabled="saving" @click="applyPreset('unlimited')">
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
            :placeholder="t('training_core.userQuota.batch.copyPlaceholder')"
            :aria-label="t('training_core.userQuota.batch.copyPlaceholder')"
            class="batch-user-quota-dialog__copy-select"
            @update:model-value="loadFromSourceUser"
          />
        </div>

        <v-alert v-if="formError" type="error" variant="tonal" density="compact" closable @click:close="formError = ''">
          {{ formError }}
        </v-alert>

        <v-alert v-if="failures.length" type="warning" variant="tonal" density="compact">
          <div class="font-weight-medium mb-1">{{ t('training_core.userQuota.batch.failedUsersLabel') }}</div>
          <ul class="batch-user-quota-dialog__failure-list">
            <li v-for="item in failures" :key="item.userId">
              <strong>{{ item.label }}</strong>: {{ item.reason }}
            </li>
          </ul>
        </v-alert>

        <v-progress-linear v-if="saving" :model-value="progressPercent" color="primary" height="6" rounded />
        <div v-if="saving" class="text-caption text-medium-emphasis">
          {{ t('training_core.userQuota.batch.applyingProgress', { done: progressDone, total: userIds.length }) }}
        </div>

        <section class="batch-user-quota-dialog__section" :class="{ 'is-disabled': !applyMonthly }">
          <div class="batch-user-quota-dialog__section-head">
            <v-checkbox
              v-model="applyMonthly"
              color="primary"
              density="compact"
              hide-details
              :label="t('training_core.userQuota.batch.applyMonthly')"
            />
            <v-switch
              v-if="applyMonthly"
              v-model="draft.monthlyUnlimited"
              color="primary"
              density="compact"
              inset
              hide-details
              :label="t('training_core.userPools.edit.unlimited')"
            />
          </div>
          <div v-if="applyMonthly && !draft.monthlyUnlimited" class="batch-user-quota-dialog__section-fields">
            <v-text-field
              v-model.trim="draft.monthlyLimitInput"
              type="number"
              min="0"
              step="0.5"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              :label="t('training_core.userPools.edit.monthlyQuota')"
              :suffix="t('training_core.userQuota.monthly.unitGpuHours')"
            />
          </div>
        </section>

        <section class="batch-user-quota-dialog__section" :class="{ 'is-disabled': !applyConcurrency }">
          <div class="batch-user-quota-dialog__section-head">
            <v-checkbox
              v-model="applyConcurrency"
              color="primary"
              density="compact"
              hide-details
              :label="t('training_core.userQuota.batch.applyConcurrency')"
            />
            <span v-if="applyConcurrency" class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.edit.blankUnlimitedHint') }}</span>
          </div>
          <div v-if="applyConcurrency" class="batch-user-quota-dialog__grid-2">
            <v-text-field
              v-model.trim="draft.gpuCardsLimitInput"
              type="number"
              min="0"
              step="1"
              variant="outlined"
              density="comfortable"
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
              density="comfortable"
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
              density="comfortable"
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
              density="comfortable"
              hide-details="auto"
              clearable
              :label="t('training_core.userQuota.edit.workspaceConcurrencyLimit')"
              :placeholder="t('training_core.userQuota.summary.unlimited')"
            />
          </div>
        </section>

        <section class="batch-user-quota-dialog__section" :class="{ 'is-disabled': !applyHardware }">
          <div class="batch-user-quota-dialog__section-head">
            <v-checkbox
              v-model="applyHardware"
              color="primary"
              density="compact"
              hide-details
              :label="t('training_core.userQuota.batch.applyHardware')"
            />
            <span v-if="applyHardware" class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.edit.blankUnlimitedHint') }}</span>
          </div>
          <div v-if="applyHardware" class="batch-user-quota-dialog__grid-2">
            <v-text-field
              v-model.trim="draft.cpuCoresLimitInput"
              type="number"
              min="0"
              step="1"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              clearable
              :label="t('training_core.userPools.edit.cpuCoresLimit')"
              :placeholder="t('training_core.userQuota.summary.unlimited')"
            />
            <v-text-field
              v-model.trim="draft.cpuModelInput"
              variant="outlined"
              density="comfortable"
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
              density="comfortable"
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
              density="comfortable"
              hide-details="auto"
              clearable
              :label="t('training_core.userPools.edit.storageGbLimit')"
              :placeholder="t('training_core.userPools.edit.storageGbLimitUnconfigured')"
            />
            <v-select
              v-model="draft.runnerKindLimitInput"
              :items="runnerOptions"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              :label="t('training_core.userPools.edit.runnerKindLimit')"
            />
          </div>
        </section>

        <section class="batch-user-quota-dialog__section" :class="{ 'is-disabled': !applyGranular }">
          <div class="batch-user-quota-dialog__section-head">
            <v-checkbox
              v-model="applyGranular"
              color="primary"
              density="compact"
              hide-details
              :label="t('training_core.userQuota.batch.applyGranular')"
            />
          </div>
          <div v-if="applyGranular" class="batch-user-quota-dialog__granular">
            <div class="batch-user-quota-dialog__subblock">
              <div class="batch-user-quota-dialog__subblock-head">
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
              <div v-for="(row, index) in draft.gpuRuleRows" :key="`batch-gpu-${index}`" class="batch-user-quota-dialog__rule-row batch-user-quota-dialog__rule-row--gpu">
                <v-text-field v-model.trim="row.vendor" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.headers.vendor')" :placeholder="t('training_core.userQuota.edit.vendorPlaceholder')" />
                <v-text-field v-model.trim="row.model" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.headers.model')" :placeholder="t('training_core.userQuota.edit.modelPlaceholder')" />
                <v-text-field v-model.trim="row.memoryGb" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.memoryGib')" />
                <v-text-field v-model.trim="row.limit" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.cardLimit')" />
                <v-btn icon="mdi-delete-outline" size="small" variant="text" color="error" :aria-label="t('training_core.common.actions.delete', '删除')" @click="draft.gpuRuleRows.splice(index, 1)" />
              </div>
            </div>

            <div class="batch-user-quota-dialog__subblock">
              <div class="batch-user-quota-dialog__subblock-head">
                <span class="font-weight-medium text-body-2">{{ t('training_core.userQuota.edit.runtimeRules') }}</span>
                <v-btn size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-plus" @click="addRuntimeRule">
                  {{ t('training_core.userQuota.edit.addRule') }}
                </v-btn>
              </div>
              <div v-for="(row, index) in draft.runtimeRuleRows" :key="`batch-runtime-${index}`" class="batch-user-quota-dialog__rule-row batch-user-quota-dialog__rule-row--pair">
                <v-text-field v-model.trim="row.type" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.instanceType')" :placeholder="t('training_core.userQuota.edit.instanceTypePlaceholder')" />
                <v-text-field v-model.trim="row.limit" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.instanceLimit')" />
                <v-btn icon="mdi-delete-outline" size="small" variant="text" color="error" :aria-label="t('training_core.common.actions.delete', '删除')" @click="draft.runtimeRuleRows.splice(index, 1)" />
              </div>
            </div>

            <div class="batch-user-quota-dialog__subblock">
              <div class="batch-user-quota-dialog__subblock-head">
                <span class="font-weight-medium text-body-2">{{ t('training_core.userQuota.edit.storageRules') }}</span>
                <v-btn size="x-small" rounded="lg" variant="outlined" prepend-icon="mdi-plus" @click="addStorageRule">
                  {{ t('training_core.userQuota.edit.addRule') }}
                </v-btn>
              </div>
              <div v-for="(row, index) in draft.storageRuleRows" :key="`batch-storage-${index}`" class="batch-user-quota-dialog__rule-row batch-user-quota-dialog__rule-row--pair">
                <v-select v-model="row.type" :items="storageTypeOptions" item-title="title" item-value="value" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.storageType')" />
                <v-text-field v-model.trim="row.quotaGib" type="number" min="0" step="1" density="compact" variant="outlined" hide-details :label="t('training_core.userQuota.edit.quotaGib')" />
                <v-btn icon="mdi-delete-outline" size="small" variant="text" color="error" :aria-label="t('training_core.common.actions.delete', '删除')" @click="draft.storageRuleRows.splice(index, 1)" />
              </div>
            </div>
          </div>
        </section>
      </v-card-text>

      <v-card-actions class="px-5 py-3">
        <v-spacer />
        <v-btn variant="text" rounded="lg" :disabled="saving" @click="emit('update:modelValue', false)">
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          color="primary"
          variant="flat"
          rounded="lg"
          :loading="saving"
          :disabled="saving || !userIds.length"
          @click="applyBatch"
        >
          {{ t('training_core.userQuota.batch.applyAction', { count: userIds.length }) }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import {
  parseUserPoolDetail,
  type UserPoolItem,
} from '../composables/userPoolParsers.ts'
import {
  buildConcurrencyPayload,
  buildGranularPayload,
  buildHardwarePayload,
  buildMonthlyPayload,
  buildPresetQuotaDraft,
  createEmptyQuotaDraft,
  hydrateQuotaDraft,
  mergeInventoryGpuDrafts,
  type QuotaPresetId,
  type UserQuotaDraft,
} from '../composables/userQuotaForm.ts'
import type { GpuQuotaRow } from '../composables/userQuotaParsers.ts'

interface FailureEntry {
  userId: number
  label: string
  reason: string
}

const props = withDefaults(defineProps<{
  modelValue: boolean
  userIds: number[]
  userLabels?: Record<number, string>
  availableUsers?: UserPoolItem[]
  inventoryGpus?: GpuQuotaRow[]
}>(), {
  userLabels: () => ({}),
  availableUsers: () => [],
  inventoryGpus: () => [],
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  applied: [result: { succeeded: number; failed: number }]
}>()

const { apiCall, showSuccess, showWarning, showInfo } = useTrainingApi()
const { t } = useTrainingI18n()

const applyMonthly = ref(true)
const applyConcurrency = ref(false)
const applyHardware = ref(false)
const applyGranular = ref(false)
const draft = ref<UserQuotaDraft>(createEmptyQuotaDraft())
const copySourceUserId = ref<number | null>(null)
const loadingSource = ref(false)
const saving = ref(false)
const progressDone = ref(0)
const formError = ref('')
const failures = ref<FailureEntry[]>([])

const progressPercent = computed(() => {
  if (!props.userIds.length) return 0
  return Math.round((progressDone.value / props.userIds.length) * 100)
})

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
  props.availableUsers
    .filter(user => Number.isInteger(Number(user.user_id)) && Number(user.user_id) > 0)
    .map(user => ({
      title: user.username ? `${user.username} (#${user.user_id})` : `#${user.user_id}`,
      value: Number(user.user_id),
    }))
))

watch(
  () => props.modelValue,
  open => {
    if (!open) return
    formError.value = ''
    failures.value = []
    progressDone.value = 0
    copySourceUserId.value = null
    applyMonthly.value = true
    applyConcurrency.value = false
    applyHardware.value = false
    applyGranular.value = false
    draft.value = createEmptyQuotaDraft()
  },
)

function applyPreset(preset: QuotaPresetId): void {
  formError.value = ''
  draft.value = buildPresetQuotaDraft(preset)
  applyMonthly.value = true
  applyConcurrency.value = true
  applyHardware.value = true
  applyGranular.value = preset === 'unlimited'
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
    applyMonthly.value = true
    applyConcurrency.value = (
      detail.gpu_cards_limit !== null
      || detail.runtime_instances_limit !== null
      || detail.training_concurrency_limit !== null
      || detail.workspace_concurrency_limit !== null
    )
    applyHardware.value = (
      detail.cpu_cores_limit !== null
      || Boolean(detail.cpu_model)
      || detail.memory_gb_limit !== null
      || detail.storage_gb_limit !== null
      || Boolean(detail.runner_kind_limit)
    )
    applyGranular.value = (
      detail.gpu_quotas.length > 0
      || detail.runtime_instance_quotas.length > 0
      || detail.storage_quotas.length > 0
    )
    const sourceName = detail.username || props.userLabels[sourceUserId] || `#${sourceUserId}`
    showInfo(t('training_core.userQuota.batch.copyLoaded', { user: sourceName }))
  } catch (err: unknown) {
    formError.value = trainingApiErrorMessage(err, t('training_core.userPools.messages.operationFailed'))
  } finally {
    loadingSource.value = false
  }
}

function importInventoryGpus(): void {
  draft.value.gpuRuleRows = mergeInventoryGpuDrafts(draft.value.gpuRuleRows, props.inventoryGpus)
}

function addGpuRule(): void {
  draft.value.gpuRuleRows.push({ vendor: '', model: '', memoryGb: '', limit: '' })
}

function addRuntimeRule(): void {
  draft.value.runtimeRuleRows.push({ type: '', limit: '' })
}

function addStorageRule(): void {
  const used = new Set(draft.value.storageRuleRows.map(item => item.type))
  const nextType = storageTypeOptions.value.find(option => !used.has(option.value))?.value || 'workspace'
  draft.value.storageRuleRows.push({ type: nextType, quotaGib: '' })
}

async function applyBatch(): Promise<void> {
  if (saving.value || !props.userIds.length) return
  formError.value = ''
  failures.value = []

  if (!applyMonthly.value && !applyConcurrency.value && !applyHardware.value && !applyGranular.value) {
    formError.value = t('training_core.userQuota.batch.noSectionSelected')
    return
  }

  let payload: Record<string, unknown> = {}
  try {
    if (applyMonthly.value) payload = { ...payload, ...buildMonthlyPayload(draft.value, t) }
    if (applyConcurrency.value) payload = { ...payload, ...buildConcurrencyPayload(draft.value, t) }
    if (applyHardware.value) payload = { ...payload, ...buildHardwarePayload(draft.value, t) }
    if (applyGranular.value) payload = { ...payload, ...buildGranularPayload(draft.value, t) }
  } catch (err: unknown) {
    formError.value = err instanceof Error ? err.message : t('training_core.userPools.messages.invalidResourceLimit')
    return
  }

  saving.value = true
  progressDone.value = 0
  let succeeded = 0
  const failedItems: FailureEntry[] = []

  try {
    const targets = [...props.userIds]
    let cursor = 0
    const workerCount = Math.min(4, targets.length)
    const runWorker = async (): Promise<void> => {
      while (cursor < targets.length) {
        const userId = targets[cursor]
        cursor += 1
        try {
          const response = await apiCall<unknown>(
            client => client.post<unknown>(trainingEndpoints.userPools.update(userId), payload),
            { silent: true },
          )
          if (response) {
            succeeded += 1
          } else {
            failedItems.push({
              userId,
              label: props.userLabels[userId] || `#${userId}`,
              reason: t('training_core.userPools.messages.operationFailed'),
            })
          }
        } catch (err: unknown) {
          failedItems.push({
            userId,
            label: props.userLabels[userId] || `#${userId}`,
            reason: trainingApiErrorMessage(err, t('training_core.userPools.messages.operationFailed')),
          })
        } finally {
          progressDone.value += 1
        }
      }
    }
    await Promise.all(Array.from({ length: workerCount }, () => runWorker()))

    failures.value = failedItems
    emit('applied', { succeeded, failed: failedItems.length })

    if (!failedItems.length) {
      showSuccess(t('training_core.userQuota.batch.completed', { succeeded }))
      emit('update:modelValue', false)
    } else {
      showWarning(t('training_core.userQuota.batch.partialFailed', { succeeded, failed: failedItems.length }))
    }
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.batch-user-quota-dialog__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.batch-user-quota-dialog__body {
  display: grid;
  gap: 16px;
  padding-top: 12px;
}

.batch-user-quota-dialog__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-surface-variant), 0.25);
}

.batch-user-quota-dialog__presets {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.batch-user-quota-dialog__copy-select {
  min-width: 240px;
  max-width: 320px;
}

.batch-user-quota-dialog__failure-list {
  margin: 0;
  padding-inline-start: 18px;
  font-size: 0.82rem;
}

.batch-user-quota-dialog__section {
  display: grid;
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: var(--sm-radius, 8px);
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.batch-user-quota-dialog__section.is-disabled {
  background: rgba(var(--v-theme-surface-variant), 0.18);
  opacity: 0.78;
}

.batch-user-quota-dialog__section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.batch-user-quota-dialog__section-fields {
  max-width: 340px;
}

.batch-user-quota-dialog__grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.batch-user-quota-dialog__granular {
  display: grid;
  gap: 14px;
}

.batch-user-quota-dialog__subblock {
  display: grid;
  gap: 8px;
}

.batch-user-quota-dialog__subblock-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.batch-user-quota-dialog__rule-row {
  display: grid;
  gap: 8px;
  align-items: center;
}

.batch-user-quota-dialog__rule-row--gpu {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.1fr) minmax(0, 0.8fr) minmax(0, 0.8fr) auto;
}

.batch-user-quota-dialog__rule-row--pair {
  grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr) auto;
}

@media (max-width: 639px) {
  .batch-user-quota-dialog__copy-select {
    max-width: none;
    width: 100%;
  }

  .batch-user-quota-dialog__grid-2,
  .batch-user-quota-dialog__rule-row--gpu,
  .batch-user-quota-dialog__rule-row--pair {
    grid-template-columns: 1fr;
  }
}
</style>
