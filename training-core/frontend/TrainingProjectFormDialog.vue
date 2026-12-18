<template>
  <v-dialog
    :model-value="modelValue"
    max-width="720"
    scrollable
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="training-project-form">
      <v-card-title class="training-project-form__header">
        <v-icon class="training-project-form__icon" icon="mdi-chip" />
        <div class="training-project-form__title">
          <h2>{{ t('training_core.projectForm.title', '新建训练项目') }}</h2>
        </div>
        <v-btn
          icon="mdi-close"
          variant="text"
          density="comfortable"
          class="training-project-form__close"
          :disabled="submitting"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="training-project-form-close"
          @click="close"
        />
      </v-card-title>

      <v-card-text class="training-project-form__body">
        <div class="training-project-form__grid">
          <div class="training-project-form__field">
            <label for="training-project-name">{{ t('training_core.projectForm.fields.name', '项目名称') }} <span aria-hidden="true">*</span></label>
            <v-text-field
              id="training-project-name"
              :model-value="form.name"
              density="comfortable"
              variant="outlined"
              :placeholder="t('training_core.projectForm.placeholders.name', '请输入项目名称')"
              hide-details="auto"
              autofocus
              :disabled="submitting"
              :error="Boolean(displayNameError)"
              :error-messages="displayNameError"
              data-test="training-project-name"
              @update:model-value="updateField('name', $event)"
            />
          </div>

          <div class="training-project-form__field">
            <label for="training-project-slug">{{ t('training_core.projectForm.fields.slug', '项目标识（可选）') }}</label>
            <v-text-field
              id="training-project-slug"
              :model-value="form.slug"
              density="comfortable"
              variant="outlined"
              :placeholder="t('training_core.projectForm.placeholders.slug', '小写字母、数字、短横线')"
              hide-details="auto"
              :disabled="submitting"
              data-test="training-project-slug"
              @update:model-value="updateField('slug', $event)"
            />
          </div>

          <div class="training-project-form__field">
            <label for="training-project-quota">{{ t('training_core.projectForm.fields.quota', 'GPU 配额（GPU·小时）') }} <span aria-hidden="true">*</span></label>
            <v-text-field
              id="training-project-quota"
              :model-value="form.pool_total_gpu_hours"
              type="number"
              density="comfortable"
              variant="outlined"
              :placeholder="t('training_core.projectForm.placeholders.quota', '请输入配额，如 780')"
              hide-details="auto"
              :disabled="submitting"
              :error="Boolean(displayQuotaError)"
              :error-messages="displayQuotaError"
              data-test="training-project-quota"
              @update:model-value="updateField('pool_total_gpu_hours', $event)"
            />
            <v-alert
              v-if="form.pool_total_gpu_hours === '0'"
              type="warning"
              density="compact"
              variant="tonal"
              class="mt-1"
              data-test="quota-zero-warning"
            >
              {{ t('training_core.projectForm.warnings.zeroQuota', '配额为 0 时无法提交训练任务，请在项目创建后及时分配 GPU·小时。') }}
            </v-alert>
          </div>

          <div class="training-project-form__field">
            <label for="training-project-threshold">{{ t('training_core.projectForm.fields.autoApproveThreshold', '自动审批阈值（可选）') }}</label>
            <v-text-field
              id="training-project-threshold"
              :model-value="form.agent_auto_approve_threshold_gpu_hours"
              type="number"
              density="comfortable"
              variant="outlined"
              :placeholder="t('training_core.projectForm.placeholders.autoApproveThreshold', '请输入阈值，如 300')"
              hide-details="auto"
              :disabled="submitting"
              :error="Boolean(displayThresholdError)"
              :error-messages="displayThresholdError"
              data-test="training-project-threshold"
              @update:model-value="updateField('agent_auto_approve_threshold_gpu_hours', $event)"
            />
          </div>

          <div class="training-project-form__field">
            <label for="training-project-image">{{ t('training_core.projectForm.fields.defaultImage', '默认镜像（可选）') }}</label>
            <v-combobox
              id="training-project-image"
              :model-value="form.default_image"
              :items="imageOptions"
              item-title="title"
              item-value="value"
              :return-object="false"
              :hide-no-data="false"
              :loading="loadingImages"
              :no-data-text="imageEmptyText"
              :placeholder="t('training_core.projectForm.placeholders.defaultImage')"
              density="comfortable"
              variant="outlined"
              clearable
              hide-details="auto"
              :disabled="submitting"
              data-test="training-project-image"
              @update:model-value="updateField('default_image', $event)"
            />
            <div v-if="imageCatalogError" class="training-project-form__image-error">
              <span>{{ t('training_core.projectForm.hints.defaultImageLoadFailed', '镜像目录加载失败，可直接输入镜像引用') }}</span>
              <v-btn
                size="x-small"
                variant="text"
                :loading="loadingImages"
                data-test="training-project-image-retry"
                @click="loadContainerImageOptions"
              >
                {{ t('training_core.common.actions.retry', '重试') }}
              </v-btn>
            </div>
          </div>

          <!-- 节点组属于后端历史兼容字段；当前 Training UI 不提供节点组/集群选择能力。 -->
        </div>

        <div class="training-project-form__field training-project-form__field--full">
          <label for="training-project-description">{{ t('training_core.projectForm.fields.description', '项目描述') }}</label>
          <v-textarea
            id="training-project-description"
            :model-value="form.description"
            density="comfortable"
            variant="outlined"
            rows="4"
            :placeholder="t('training_core.projectForm.placeholders.description', '请输入项目描述（可选）')"
            hide-details="auto"
            :disabled="submitting"
            data-test="training-project-description"
            @update:model-value="updateField('description', $event)"
          />
        </div>
      </v-card-text>

      <v-divider />

      <v-card-actions class="training-project-form__actions">
        <v-btn
          variant="outlined"
          :disabled="submitting"
          data-test="training-project-cancel"
          @click="close"
        >
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          color="primary"
          :loading="submitting"
          :disabled="submitting || !isValid"
          data-test="training-project-submit"
          @click="submit"
        >
          {{ t('training_core.common.actions.save', '保存') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingApi } from './composables/useTrainingApi.ts'

interface TrainingProjectFormModel {
  name: string
  slug: string
  pool_total_gpu_hours: string
  agent_auto_approve_threshold_gpu_hours: string
  default_image: string
  group_id: string
  description: string
}

interface ContainerImageCatalogItem {
  repository?: string
  tag?: string
  architecture?: string
  push_reference?: string
}

interface ContainerImageOption {
  title: string
  value: string
  props?: { subtitle: string }
}

const props = defineProps<{
  modelValue: boolean
  submitting: boolean
  form: TrainingProjectFormModel
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'update:form', value: TrainingProjectFormModel): void
  (event: 'submit'): void
}>()

const { t } = useTrainingI18n()
const { apiCall, httpClient } = useTrainingApi()
const form = computed(() => props.form)
const imageOptions = ref<ContainerImageOption[]>([])
const loadingImages = ref(false)
const imageCatalogError = ref(false)
let imageCatalogRequest = 0
const touched = ref<Record<keyof TrainingProjectFormModel, boolean>>({
  name: false,
  slug: false,
  pool_total_gpu_hours: false,
  agent_auto_approve_threshold_gpu_hours: false,
  default_image: false,
  group_id: false,
  description: false,
})

const nameError = computed(() => {
  if (!form.value.name?.trim()) return t('training_core.projectForm.validation.nameRequired', '项目名称必填')
  return ''
})
const quotaError = computed(() => {
  if (form.value.pool_total_gpu_hours === '') return t('training_core.projectForm.validation.quotaRequired', 'GPU 配额必填')
  if (Number(form.value.pool_total_gpu_hours) < 0) return t('training_core.projectForm.validation.quotaNonNegative', '配额不能为负')
  return ''
})
const thresholdError = computed(() => {
  if (form.value.agent_auto_approve_threshold_gpu_hours === '') return ''
  if (Number(form.value.agent_auto_approve_threshold_gpu_hours) < 0) return t('training_core.projectForm.validation.thresholdNonNegative', '自动审批阈值不能为负')
  return ''
})
const isValid = computed(() => {
  return !nameError.value && !quotaError.value && !thresholdError.value
})
const displayNameError = computed(() => touched.value.name ? nameError.value : '')
const displayQuotaError = computed(() => touched.value.pool_total_gpu_hours ? quotaError.value : '')
const displayThresholdError = computed(() => touched.value.agent_auto_approve_threshold_gpu_hours ? thresholdError.value : '')
const imageEmptyText = computed(() => {
  if (loadingImages.value) return t('training_core.common.loading', '加载中...')
  if (imageCatalogError.value || !httpClient) {
    return t('training_core.projectForm.hints.defaultImageLoadFailed', '镜像目录加载失败，可直接输入镜像引用')
  }
  return t('training_core.projectForm.hints.defaultImageEmpty', '暂无已发布镜像，可直接输入镜像引用')
})

watch(() => props.modelValue, (open) => {
  if (!open) {
    imageCatalogRequest += 1
    loadingImages.value = false
    return
  }
  touched.value = {
    name: false,
    slug: false,
    pool_total_gpu_hours: false,
    agent_auto_approve_threshold_gpu_hours: false,
    default_image: false,
    group_id: false,
    description: false,
  }
  void loadContainerImageOptions()
}, { immediate: true })

/** 将镜像目录条目转换为自动完成选项，值使用节点实际拉取的镜像引用。
 *
 * title 必须与 value 完全一致：VCombobox 选择后会把 item.title 回填到搜索框，
 * 用户在选中项上再按 Enter 时会把搜索框文本当成新值提交；若 title 带展示后缀，
 * 该后缀会被写入 default_image 并最终当作 docker_image 使用。
 */
function toImageOption(item: ContainerImageCatalogItem): ContainerImageOption | null {
  const value = String(item.push_reference || '').trim()
    || [item.repository, item.tag].filter(Boolean).join(':')
  if (!value) return null
  const architecture = String(item.architecture || '').trim()
  return {
    title: value,
    value,
    props: architecture ? { subtitle: architecture } : undefined,
  }
}

/** 加载已发布容器镜像目录；失败时保留自由输入能力。 */
async function loadContainerImageOptions(): Promise<void> {
  if (!httpClient) {
    loadingImages.value = false
    return
  }
  const request = ++imageCatalogRequest
  loadingImages.value = true
  imageCatalogError.value = false
  try {
    const resp = await apiCall<{ list?: ContainerImageCatalogItem[] }>(
      (client) => client.get<{ list?: ContainerImageCatalogItem[] }>(
        trainingEndpoints.envPresets.catalogContainerImages({ limit: 100 }),
      ),
      { silent: true },
    )
    if (request !== imageCatalogRequest) return
    const options = new Map<string, ContainerImageOption>()
    for (const item of Array.isArray(resp?.list) ? resp.list : []) {
      const option = toImageOption(item)
      if (option && !options.has(option.value)) options.set(option.value, option)
    }
    imageOptions.value = [...options.values()]
  } catch {
    if (request !== imageCatalogRequest) return
    imageOptions.value = []
    imageCatalogError.value = true
  } finally {
    if (request === imageCatalogRequest) loadingImages.value = false
  }
}

/** 将 Vuetify 表单回调值规范化为字符串，避免 null/undefined 泄漏到 payload。 */
function normalizeValue(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value !== 'string' && typeof value !== 'number' && typeof value !== 'boolean') return ''
  return String(value)
}

/** 更新单个字段并标记 touched，以便只展示用户已交互字段的校验错误。 */
function updateField(key: keyof TrainingProjectFormModel, value: unknown): void {
  touched.value[key] = true
  emit('update:form', {
    ...form.value,
    [key]: normalizeValue(value),
  })
}

/** 关闭弹窗；提交中禁止关闭，避免重复提交或丢失状态。 */
function close(): void {
  if (props.submitting) return
  emit('update:modelValue', false)
}

/** 校验表单并通知父组件执行真实创建 API。 */
function submit(): void {
  if (!isValid.value || props.submitting) {
    touched.value.name = true
    touched.value.pool_total_gpu_hours = true
    touched.value.agent_auto_approve_threshold_gpu_hours = true
    return
  }
  emit('submit')
}
</script>

<style scoped>
.training-project-form {
  border-radius: var(--sm-radius, 8px);
}

.training-project-form__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-project-form__icon {
  flex: 0 0 28px;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  font-size: 16px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
}

.training-project-form__title {
  flex: 1 1 auto;
  min-width: 0;
}

.training-project-form__close {
  flex: 0 0 auto;
  margin-inline-start: auto;
}

.training-project-form__title h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  letter-spacing: 0;
}

.training-project-form__title p {
  margin: 2px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  line-height: 1.35;
}

.training-project-form__body {
  display: grid;
  gap: 16px;
  padding: 16px 18px;
}

.training-project-form__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: start;
  gap: 24px 16px;
}

.training-project-form__field {
  display: grid;
  grid-template-rows: auto auto;
  align-content: start;
  gap: 8px;
  min-width: 0;
}

.training-project-form__field :deep(.v-input) {
  align-self: start;
}

.training-project-form__field--full {
  grid-column: 1 / -1;
}

.training-project-form__field label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 0.875rem;
  font-weight: 600;
  line-height: 1.35;
}

.training-project-form__field label span {
  margin-left: 4px;
  color: rgb(var(--v-theme-error));
}

.training-project-form__field p {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.82rem;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.training-project-form__image-error {
  display: flex;
  align-items: center;
  gap: 4px;
  color: rgb(var(--v-theme-error));
  font-size: 0.82rem;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.training-project-form__actions {
  justify-content: flex-end;
  gap: 8px;
  min-height: 48px;
  padding: 10px 18px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
}

@media (max-width: 720px) {
  .training-project-form__header {
    padding: 20px 20px 12px;
  }

  .training-project-form__body {
    gap: 20px;
    padding: 8px 20px 20px;
  }

  .training-project-form__grid {
    grid-template-columns: 1fr;
    gap: 20px;
  }

  .training-project-form__actions {
    flex-direction: column-reverse;
    padding: 16px 20px 20px;
  }

  .training-project-form__actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
