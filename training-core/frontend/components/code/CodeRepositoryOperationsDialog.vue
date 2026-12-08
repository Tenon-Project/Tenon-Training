<template>
  <v-dialog :model-value="modelValue" max-width="560" scrollable @update:model-value="emit('update:modelValue', $event)">
    <v-card>
      <v-card-title class="repository-operations__title">
        <span>{{ t('training_core.codeWorkspace.operations.title') }}</span>
        <v-btn
          icon="mdi-close"
          variant="text"
          :aria-label="t('training_core.common.actions.close')"
          @click="emit('update:modelValue', false)"
        />
      </v-card-title>
      <v-card-text>
        <div v-if="loading" class="repository-operations__state">
          <v-progress-linear indeterminate color="primary" />
          <span>{{ t('training_core.codeWorkspace.state.loading') }}</span>
        </div>
        <v-alert v-else-if="errorMessage" type="warning" variant="tonal" density="compact" role="alert">
          <div class="repository-operations__alert">
            <span>{{ errorMessage }}</span>
            <v-btn size="small" variant="text" @click="load">{{ t('training_core.codeWorkspace.actions.retry') }}</v-btn>
          </div>
        </v-alert>
        <div v-else-if="!operations.length" class="repository-operations__state">
          <v-icon icon="mdi-playlist-check" size="28" aria-hidden="true" />
          <span>{{ t('training_core.codeWorkspace.operations.empty') }}</span>
        </div>
        <ul v-else class="repository-operations__list">
          <li v-for="operation in operations" :key="operation.id" class="repository-operations__row">
            <v-icon
              :icon="operation.state === 'failed' ? 'mdi-alert-circle-outline' : 'mdi-source-repository'"
              :color="operation.state === 'failed' ? 'error' : undefined"
              size="20"
              aria-hidden="true"
            />
            <div class="repository-operations__identity">
              <strong>{{ operation.name }}</strong>
              <span>{{ progressText(operation) }}</span>
              <span v-if="operation.error_code">{{ failureText(operation.error_code) }}</span>
            </div>
            <v-chip size="small" :color="operation.state === 'failed' ? 'error' : 'info'" variant="tonal">
              {{ stateText(operation.state) }}
            </v-chip>
            <v-btn
              v-if="operation.state === 'failed'"
              size="small"
              variant="tonal"
              color="primary"
              :loading="retrying === operation.id"
              :disabled="Boolean(retrying)"
              @click="retry(operation)"
            >
              {{ t('training_core.common.actions.retry') }}
            </v-btn>
          </li>
        </ul>
        <v-pagination
          v-if="total > pageSize"
          :model-value="page"
          :length="Math.ceil(total / pageSize)"
          density="compact"
          :total-visible="3"
          :disabled="loading || Boolean(retrying)"
          @update:model-value="changePage"
        />
      </v-card-text>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useTrainingApi } from '../../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../../composables/trainingEndpoints.ts'
import {
  parseManagedRepositoryOperation,
  parseManagedRepositoryOperations,
  type ManagedRepositoryOperation,
} from '../../composables/managedRepositoryParsers.ts'

const props = defineProps<{
  modelValue: boolean
  projectId: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  changed: []
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const operations = ref<ManagedRepositoryOperation[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const loading = ref(false)
const errorMessage = ref('')
const retrying = ref('')
let serial = 0

const knownStates = ['queued', 'running', 'syncing', 'completed', 'failed'] as const

function stateText(state: string): string {
  const known = knownStates.includes(state as typeof knownStates[number]) ? state : 'failed'
  return t(`training_core.codeWorkspace.operations.states.${known}`)
}

function failureText(code: string): string {
  const known = ['permission_denied', 'provider_unavailable', 'retry_exhausted', 'project_unavailable', 'storage_limit']
  return t(`training_core.codeWorkspace.operations.errors.${known.includes(code) ? code : 'provisioning_failed'}`)
}

/** 展示尝试次数与最近进展时间；后端 updated_at 为 ISO 8601。 */
function progressText(operation: ManagedRepositoryOperation): string {
  const time = new Date(operation.updated_at).toLocaleString()
  return t(
    'training_core.codeWorkspace.operations.progress',
    '第 {count} 次尝试 · 最近进展 {time}',
    { count: operation.attempts, time },
  )
}

async function load(): Promise<void> {
  const project = props.projectId
  if (!project) return
  const request = ++serial
  const current = () => request === serial && project === props.projectId
  loading.value = true
  errorMessage.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get(trainingEndpoints.code.managedOperations(project, page.value)),
      { silent: true },
    )
    if (!current()) return
    const parsed = parseManagedRepositoryOperations(response, project, page.value)
    operations.value = parsed.list
    total.value = parsed.total
    // 分页越界收敛：末页最后一条被移除后回退到有效页。
    const lastPage = Math.max(1, Math.ceil(total.value / pageSize))
    if (page.value > lastPage) {
      page.value = lastPage
      void load()
      return
    }
  } catch {
    if (current()) errorMessage.value = t('training_core.codeWorkspace.operations.loadFailed')
  } finally {
    if (current()) loading.value = false
  }
}

function changePage(value: number): void {
  if (!Number.isInteger(value) || value < 1) return
  page.value = value
  void load()
}

async function retry(operation: ManagedRepositoryOperation): Promise<void> {
  const project = props.projectId
  if (!project || retrying.value || operation.state !== 'failed') return
  retrying.value = operation.id
  errorMessage.value = ''
  let refresh = false
  try {
    const response = await apiCall<unknown>(
      client => client.post(
        trainingEndpoints.code.managedRetry(project, operation.id),
        { expected_version: operation.version },
      ),
      { silent: true },
    )
    if (project !== props.projectId) return
    const updated = parseManagedRepositoryOperation(response, project, operation.id)
    operations.value = operations.value.map(row => (row.id === updated.id ? updated : row))
    emit('changed')
    refresh = true
  } catch {
    if (project === props.projectId) {
      errorMessage.value = t('training_core.codeWorkspace.operations.retryFailed')
    }
  } finally {
    // 按操作 id 复位，避免被 load() 内部的序列号推进误判为过期请求。
    if (retrying.value === operation.id) retrying.value = ''
  }
  // 重试是异步任务：成功后再刷新一次，让用户看到最新进展。
  if (refresh) await load()
}

const isOpen = computed(() => props.modelValue)

watch(isOpen, open => {
  if (open) void load()
  else serial += 1
}, { flush: 'sync' })

watch(() => props.projectId, () => { operations.value = []; total.value = 0; page.value = 1; serial += 1 })
</script>

<style scoped>
.repository-operations__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.repository-operations__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  min-height: 140px;
  padding: 20px;
  color: rgba(var(--v-theme-on-surface), .65);
  text-align: center;
  font-size: 13px;
}
.repository-operations__alert { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.repository-operations__list { margin: 0; padding: 0; list-style: none; }
.repository-operations__row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  flex-wrap: wrap;
}
.repository-operations__row + .repository-operations__row {
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}
.repository-operations__identity { display: grid; gap: 2px; flex: 1 1 160px; min-width: 0; }
.repository-operations__identity strong { overflow-wrap: anywhere; font-size: 14px; }
.repository-operations__identity span { color: rgba(var(--v-theme-on-surface), .65); font-size: 12px; }
</style>
