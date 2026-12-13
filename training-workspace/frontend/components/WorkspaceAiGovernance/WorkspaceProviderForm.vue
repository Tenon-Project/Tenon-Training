<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useWorkspaceI18n } from '../../composables/useWorkspaceI18n.ts'
import type { InferenceProvider } from '../../composables/inferenceGovernanceParsers.ts'

interface ModelDraft {
  id: number
  name: string
}

export interface ProviderFormValue {
  name: string
  protocol: string
  base_url: string
  egress_policy: string
  timeout_seconds: number
  max_concurrency: number
  max_request_bytes: number
  max_response_bytes: number
  max_stream_seconds: number
  models: string[]
}

export interface ProviderFormSubmitPayload {
  value: ProviderFormValue
  activateAfterCreate: boolean
  provider: InferenceProvider | null
}

const NAME_PATTERN = /^[a-z][a-z0-9-]{1,62}$/
// 显示名称放开 slug 限制（后端 inference_contract 同口径）：去除首尾空白后非空、无控制字符、≤63
const DISPLAY_NAME_PATTERN = /^[^\x00-\x1f\x7f]{1,63}$/
// base_url 放开 https 强制与 IP 限制（后端 _provider_url 同口径）：http/https 根地址
const BASE_URL_PATTERN = /^https?:\/\/.+/
const MODEL_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/
const DEFAULT_TIMEOUT_SECONDS = 30
const DEFAULT_MAX_REQUEST_BYTES = 4 * 1024 * 1024
const DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
const DEFAULT_MAX_STREAM_SECONDS = 900

const props = withDefaults(defineProps<{
  modelValue?: boolean
  saving?: boolean
  provider?: InferenceProvider | null
}>(), {
  modelValue: false,
  saving: false,
  provider: null,
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  submit: [payload: ProviderFormSubmitPayload]
}>()

const { t } = useWorkspaceI18n()
const submitAttempted = ref(false)
const touched = reactive<Record<string, boolean>>({})
const advancedOpen = ref<number[]>([])
const activateAfterCreate = ref(false)
const protocols = computed(() => [
  { title: t('training_workspace.governance.protocols.openaiChat', 'OpenAI Chat'), value: 'openai_chat' },
  { title: t('training_workspace.governance.protocols.openaiResponses', 'OpenAI Responses'), value: 'openai_responses' },
  { title: t('training_workspace.governance.protocols.anthropicMessages', 'Anthropic Messages'), value: 'anthropic_messages' },
])

const form = reactive({
  name: '',
  protocol: 'openai_chat',
  baseUrl: '',
  egressPolicy: '',
  maxConcurrency: 4,
  timeoutSeconds: DEFAULT_TIMEOUT_SECONDS,
  maxRequestBytes: DEFAULT_MAX_REQUEST_BYTES,
  maxResponseBytes: DEFAULT_MAX_RESPONSE_BYTES,
  maxStreamSeconds: DEFAULT_MAX_STREAM_SECONDS,
})
const models = reactive<ModelDraft[]>([{ id: 1, name: '' }])
let nextModelId = 2

const isEditing = computed(() => props.provider !== null)

function resetFromProps(): void {
  submitAttempted.value = false
  for (const key of Object.keys(touched)) delete touched[key]
  advancedOpen.value = []
  activateAfterCreate.value = false

  if (props.provider) {
    form.name = props.provider.name
    form.protocol = props.provider.protocol
    form.baseUrl = props.provider.base_url
    form.egressPolicy = props.provider.egress_policy
    form.maxConcurrency = props.provider.max_concurrency
    form.timeoutSeconds = props.provider.timeout_seconds
    form.maxRequestBytes = props.provider.max_request_bytes
    form.maxResponseBytes = props.provider.max_response_bytes
    form.maxStreamSeconds = props.provider.max_stream_seconds
    models.splice(
      0,
      models.length,
      ...(props.provider.models_json.length
        ? props.provider.models_json.map(name => ({ id: nextModelId++, name }))
        : [{ id: nextModelId++, name: '' }]),
    )
    return
  }

  form.name = ''
  form.protocol = 'openai_chat'
  form.baseUrl = ''
  form.egressPolicy = ''
  form.maxConcurrency = 4
  form.timeoutSeconds = DEFAULT_TIMEOUT_SECONDS
  form.maxRequestBytes = DEFAULT_MAX_REQUEST_BYTES
  form.maxResponseBytes = DEFAULT_MAX_RESPONSE_BYTES
  form.maxStreamSeconds = DEFAULT_MAX_STREAM_SECONDS
  models.splice(0, models.length, { id: nextModelId++, name: '' })
}

watch(() => props.modelValue, open => {
  if (open) resetFromProps()
}, { immediate: true })

watch(() => props.provider, () => {
  if (props.modelValue) resetFromProps()
})

const normalizedModelNames = computed(() => models.map(item => item.name.trim()))

function markTouched(field: string): void {
  touched[field] = true
}

function shouldShowError(field: string): boolean {
  return submitAttempted.value || Boolean(touched[field])
}

const nameError = computed(() => {
  if (!shouldShowError('name')) return ''
  return DISPLAY_NAME_PATTERN.test(form.name.trim())
    ? ''
    : t('training_workspace.governance.provider.validation.name', '名称不能为空且不超过 63 个字符')
})

const baseUrlError = computed(() => {
  if (!shouldShowError('baseUrl')) return ''
  return BASE_URL_PATTERN.test(form.baseUrl.trim())
    ? ''
    : t('training_workspace.governance.provider.validation.baseUrl', '请输入有效的 API 根地址（http 或 https）')
})

const egressPolicyError = computed(() => {
  if (!shouldShowError('egressPolicy')) return ''
  return NAME_PATTERN.test(form.egressPolicy.trim())
    ? ''
    : t('training_workspace.governance.provider.validation.egressPolicy', '出站策略名称须为 2~63 位小写字母、数字或连字符，且以小写字母开头')
})

const maxConcurrencyError = computed(() => {
  if (!shouldShowError('maxConcurrency')) return ''
  return Number.isInteger(form.maxConcurrency) && form.maxConcurrency > 0
    ? ''
    : t('training_workspace.governance.provider.validation.maxConcurrency', '请输入大于 0 的整数')
})

function positiveIntError(field: string, value: number): string {
  if (!shouldShowError(field)) return ''
  return Number.isInteger(value) && value > 0
    ? ''
    : t('training_workspace.governance.provider.validation.positiveInt', '请输入大于 0 的整数')
}

function modelErrorAt(index: number): string {
  const field = `model-${models[index]?.id ?? index}`
  if (!shouldShowError(field)) return ''
  const name = normalizedModelNames.value[index] ?? ''
  if (!MODEL_PATTERN.test(name)) {
    return t('training_workspace.governance.provider.validation.modelName', '模型名称格式无效或包含空白字符')
  }
  const firstIndex = normalizedModelNames.value.indexOf(name)
  if (firstIndex !== index) {
    return t('training_workspace.governance.provider.validation.modelDuplicate', '模型名称不能重复')
  }
  return ''
}

const formValid = computed(() => {
  const names = normalizedModelNames.value
  return (
    DISPLAY_NAME_PATTERN.test(form.name.trim())
    && BASE_URL_PATTERN.test(form.baseUrl.trim())
    && NAME_PATTERN.test(form.egressPolicy.trim())
    && Number.isInteger(form.maxConcurrency)
    && form.maxConcurrency > 0
    && Number.isInteger(form.timeoutSeconds)
    && form.timeoutSeconds > 0
    && Number.isInteger(form.maxRequestBytes)
    && form.maxRequestBytes > 0
    && Number.isInteger(form.maxResponseBytes)
    && form.maxResponseBytes > 0
    && Number.isInteger(form.maxStreamSeconds)
    && form.maxStreamSeconds > 0
    && names.length > 0
    && names.every(name => MODEL_PATTERN.test(name))
    && new Set(names).size === names.length
  )
})

function addModel(): void {
  models.push({ id: nextModelId++, name: '' })
}

function handleModelEnter(index: number): void {
  const value = models[index]?.name.trim()
  if (value && index === models.length - 1) addModel()
}

function removeModel(id: number): void {
  if (models.length === 1) return
  const index = models.findIndex(item => item.id === id)
  if (index >= 0) models.splice(index, 1)
}

function close(): void {
  if (props.saving) return
  emit('update:modelValue', false)
}

function submit(): void {
  submitAttempted.value = true
  if (!formValid.value) return
  emit('submit', {
    value: {
      name: form.name.trim(),
      protocol: form.protocol,
      base_url: form.baseUrl.trim(),
      egress_policy: form.egressPolicy.trim(),
      timeout_seconds: form.timeoutSeconds,
      max_concurrency: form.maxConcurrency,
      max_request_bytes: form.maxRequestBytes,
      max_response_bytes: form.maxResponseBytes,
      max_stream_seconds: form.maxStreamSeconds,
      models: normalizedModelNames.value,
    },
    activateAfterCreate: !isEditing.value && activateAfterCreate.value,
    provider: props.provider ?? null,
  })
}
</script>

<template>
  <v-dialog
    :model-value="props.modelValue"
    max-width="640"
    scrollable
    :persistent="props.saving"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="provider-dialog-card">
      <v-card-title class="provider-dialog-header">
        <span>
          {{
            isEditing
              ? t('training_workspace.governance.provider.editTitle', '编辑模型提供方')
              : t('training_workspace.governance.provider.create', '新增提供方')
          }}
        </span>
        <v-btn
          icon="mdi-close"
          size="small"
          variant="text"
          :disabled="props.saving"
          :aria-label="t('training_workspace.policy.closeAria', '关闭')"
          @click="close"
        />
      </v-card-title>
      <v-divider />

      <v-card-text class="provider-dialog-body">
        <v-row dense>
          <v-col cols="12" sm="6">
            <v-text-field
              v-model="form.name"
              :label="t('training_workspace.governance.provider.name', '名称')"
              :placeholder="t('training_workspace.governance.provider.namePlaceholder', '例如 company-openai')"
              :hint="t('training_workspace.governance.provider.nameHint', '2~63 位，以小写字母开头，可包含小写字母、数字和连字符')"
              :error-messages="nameError"
              persistent-hint
              variant="outlined"
              density="comfortable"
              required
              @blur="markTouched('name')"
            />
          </v-col>
          <v-col cols="12" sm="6">
            <v-select
              v-model="form.protocol"
              :items="protocols"
              item-title="title"
              item-value="value"
              :label="t('training_workspace.governance.provider.protocol', '协议')"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              required
            />
          </v-col>
        </v-row>

        <div class="mt-4">
          <v-text-field
            v-model="form.baseUrl"
            :label="t('training_workspace.governance.provider.baseUrl', 'Base URL')"
            :placeholder="t('training_workspace.governance.provider.baseUrlPlaceholder')"
            :hint="t('training_workspace.governance.provider.baseUrlHint', '完整 API 根地址')"
            :error-messages="baseUrlError"
            persistent-hint
            variant="outlined"
            density="comfortable"
            required
            @blur="markTouched('baseUrl')"
          />
        </div>

        <v-row dense class="mt-3">
          <v-col cols="12" sm="8">
            <v-text-field
              v-model="form.egressPolicy"
              :label="t('training_workspace.governance.provider.egressPolicy', '出站策略名称')"
              :placeholder="t('training_workspace.governance.provider.egressPolicyPlaceholder')"
              :hint="t('training_workspace.governance.provider.egressPolicyHint', '工作区访问该提供方时绑定的网络出站策略标识（小写字母、数字和连字符）')"
              :error-messages="egressPolicyError"
              persistent-hint
              variant="outlined"
              density="comfortable"
              required
              @blur="markTouched('egressPolicy')"
            />
          </v-col>
          <v-col cols="12" sm="4">
            <v-text-field
              v-model.number="form.maxConcurrency"
              type="number"
              min="1"
              :label="t('training_workspace.governance.provider.maxConcurrency', '提供方最大并发')"
              :hint="t('training_workspace.governance.provider.maxConcurrencyHint', '限制该提供方允许的全局最大并发推理请求数')"
              :error-messages="maxConcurrencyError"
              persistent-hint
              variant="outlined"
              density="comfortable"
              required
              @blur="markTouched('maxConcurrency')"
            />
          </v-col>
        </v-row>

        <div class="provider-section-heading">
          <div>
            <h3 class="text-subtitle-2 font-weight-bold">
              {{ t('training_workspace.governance.provider.modelsTitle', '默认模型列表') }}<span class="text-error ms-1" aria-hidden="true">*</span>
            </h3>
            <p class="provider-section-help">
              {{ t('training_workspace.governance.provider.modelsHint', '登记该提供方支持的默认模型名称，支持在输入框按回车快速添加。') }}
            </p>
          </div>
          <v-btn size="small" variant="tonal" color="primary" prepend-icon="mdi-plus" @click="addModel">
            {{ t('training_workspace.governance.provider.addModel', '添加模型') }}
          </v-btn>
        </div>

        <div v-for="(model, index) in models" :key="model.id" class="provider-model-row">
          <v-text-field
            v-model="model.name"
            class="provider-model-input"
            :label="t('training_workspace.governance.provider.modelName', '模型名称')"
            :placeholder="t('training_workspace.governance.provider.modelNamePlaceholder')"
            :error-messages="modelErrorAt(index)"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            @blur="markTouched(`model-${model.id}`)"
            @keydown.enter.prevent="handleModelEnter(index)"
          />
          <v-btn
            icon="mdi-delete-outline"
            variant="text"
            color="error"
            :disabled="models.length === 1"
            :aria-label="t('training_workspace.governance.provider.removeModel', '移除模型 {index}', { index: index + 1 })"
            @click="removeModel(model.id)"
          />
        </div>

        <v-expansion-panels v-model="advancedOpen" variant="accordion" class="mt-4">
          <v-expansion-panel>
            <v-expansion-panel-title class="text-body-2 font-weight-medium">
              {{ t('training_workspace.governance.provider.advancedTitle', '高级限制与超时（可选）') }}
            </v-expansion-panel-title>
            <v-expansion-panel-text>
              <v-row dense>
                <v-col cols="12" sm="6">
                  <v-text-field
                    v-model.number="form.timeoutSeconds"
                    type="number"
                    min="1"
                    :label="t('training_workspace.governance.provider.timeoutSeconds', '请求超时（秒）')"
                    :error-messages="positiveIntError('timeoutSeconds', form.timeoutSeconds)"
                    variant="outlined"
                    density="comfortable"
                    hide-details="auto"
                    @blur="markTouched('timeoutSeconds')"
                  />
                </v-col>
                <v-col cols="12" sm="6">
                  <v-text-field
                    v-model.number="form.maxStreamSeconds"
                    type="number"
                    min="1"
                    :label="t('training_workspace.governance.provider.maxStreamSeconds', '流式响应超时（秒）')"
                    :error-messages="positiveIntError('maxStreamSeconds', form.maxStreamSeconds)"
                    variant="outlined"
                    density="comfortable"
                    hide-details="auto"
                    @blur="markTouched('maxStreamSeconds')"
                  />
                </v-col>
                <v-col cols="12" sm="6" class="mt-2">
                  <v-text-field
                    v-model.number="form.maxRequestBytes"
                    type="number"
                    min="1"
                    :label="t('training_workspace.governance.provider.maxRequestBytes', '最大请求体（字节）')"
                    :error-messages="positiveIntError('maxRequestBytes', form.maxRequestBytes)"
                    variant="outlined"
                    density="comfortable"
                    hide-details="auto"
                    @blur="markTouched('maxRequestBytes')"
                  />
                </v-col>
                <v-col cols="12" sm="6" class="mt-2">
                  <v-text-field
                    v-model.number="form.maxResponseBytes"
                    type="number"
                    min="1"
                    :label="t('training_workspace.governance.provider.maxResponseBytes', '最大响应体（字节）')"
                    :error-messages="positiveIntError('maxResponseBytes', form.maxResponseBytes)"
                    variant="outlined"
                    density="comfortable"
                    hide-details="auto"
                    @blur="markTouched('maxResponseBytes')"
                  />
                </v-col>
              </v-row>
            </v-expansion-panel-text>
          </v-expansion-panel>
        </v-expansion-panels>

        <div v-if="!isEditing" class="mt-4">
          <v-checkbox
            v-model="activateAfterCreate"
            color="primary"
            density="compact"
            hide-details
            :label="t('training_workspace.governance.provider.activateAfterCreate', '保存后立即启用该模型提供方')"
          />
          <p v-if="!activateAfterCreate" class="provider-section-help ms-8">
            {{ t('training_workspace.governance.provider.createDraftHint', '未勾选立即启用时，新提供方将先以「已停用」状态创建以便审阅。') }}
          </p>
        </div>
      </v-card-text>

      <v-divider />
      <v-card-actions class="provider-dialog-actions">
        <v-spacer />
        <v-btn variant="text" :disabled="props.saving" @click="close">
          {{ t('training_workspace.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn color="primary" variant="flat" :loading="props.saving" @click="submit">
          {{
            isEditing
              ? t('training_workspace.governance.provider.saveChanges', '保存修改')
              : t('training_workspace.governance.provider.create', '新增提供方')
          }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.provider-dialog-header {
  align-items: center;
  display: flex;
  font-size: 1.05rem;
  font-weight: 650;
  justify-content: space-between;
  padding: 16px 20px;
}

.provider-dialog-body {
  padding: 20px 24px !important;
}

.provider-dialog-actions {
  padding: 12px 20px;
}

.provider-section-heading {
  align-items: flex-start;
  display: flex;
  gap: 12px;
  justify-content: space-between;
  margin: 20px 0 12px;
}

.provider-section-heading h3 {
  margin: 0;
}

.provider-section-help {
  color: rgba(var(--v-theme-on-surface), .64);
  font-size: .78rem;
  line-height: 1.45;
  margin: 3px 0 0;
}

.provider-model-row {
  align-items: center;
  display: grid;
  gap: 10px;
  grid-template-columns: minmax(0, 1fr) 40px;
  margin-bottom: 12px;
}
</style>
