<template>
  <v-dialog
    :model-value="modelValue"
    max-width="640"
    :persistent="submitting"
    scrollable
    :content-props="{ 'aria-labelledby': 'training-project-form-title' }"
    @update:model-value="handleDialogModelUpdate"
  >
    <v-card class="training-project-form">
      <v-card-title class="training-project-form__header">
        <span class="training-project-form__icon" aria-hidden="true">
          <v-icon icon="mdi-rocket-launch-outline" size="18" />
        </span>
        <div class="training-project-form__title">
          <h2 id="training-project-form-title">{{ t('training_core.projectForm.title', '新建训练项目') }}</h2>
        </div>
        <v-btn
          type="button"
          icon="mdi-close"
          variant="text"
          size="small"
          class="training-project-form__close"
          :disabled="submitting"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="training-project-form-close"
          @click="close"
        />
      </v-card-title>

      <v-divider />

      <form
        class="training-project-form__form"
        novalidate
        aria-labelledby="training-project-form-title"
        @compositionstart="isComposing = true"
        @compositionend="isComposing = false"
        @submit.prevent="onFormSubmit"
      >
        <v-card-text class="training-project-form__body">
          <!-- 1. 基本信息 -->
          <section
            class="training-project-form__section"
            :aria-label="t('training_core.projectForm.sections.basic', '基本信息')"
          >
            <div class="training-project-form__field">
              <label for="training-project-name">
                {{ t('training_core.projectForm.fields.name', '项目名称') }} <span aria-hidden="true">*</span>
              </label>
              <v-text-field
                id="training-project-name"
                :model-value="form.name"
                name="name"
                density="compact"
                variant="outlined"
                :placeholder="t('training_core.projectForm.placeholders.name', '例如 YOLO11 行人检测')"
                hide-details="auto"
                autofocus
                required
                maxlength="200"
                enterkeyhint="next"
                :disabled="submitting"
                :error="Boolean(displayNameError)"
                :error-messages="displayNameError"
                data-test="training-project-name"
                @update:model-value="updateField('name', $event)"
                @keydown.enter="onNameEnter"
              />
            </div>

            <div class="training-project-form__field">
              <label for="training-project-description">
                {{ t('training_core.projectForm.fields.description', '项目描述') }}
              </label>
              <v-textarea
                id="training-project-description"
                :model-value="form.description"
                name="description"
                density="compact"
                variant="outlined"
                rows="2"
                maxlength="4096"
                :placeholder="t('training_core.projectForm.placeholders.description', '简述训练目标、数据集来源或用途（可选）')"
                hide-details="auto"
                :disabled="submitting"
                data-test="training-project-description"
                @update:model-value="updateField('description', $event)"
              />
            </div>
          </section>

          <!-- 2. 资源配额 -->
          <section
            class="training-project-form__section training-project-form__surface-block"
            :aria-label="t('training_core.projectForm.sections.quota', '资源配额')"
          >
            <p v-if="personalRemaining !== null" class="text-body-2 mb-2" data-test="project-create-personal-quota">{{ t('training_core.projectPool.personalRemaining', '个人本周期剩余额度（GPU·小时）') }}：{{ personalRemaining }}</p>
            <v-alert v-if="!canConfigureQuota" type="info" variant="tonal" density="compact" role="status" data-test="project-create-quota-admin-only">{{ quotaLoading ? t('training_core.common.loading') : t('training_core.projectForm.quotaAdminOnly', '项目初始额度为 0，由系统管理员分配后才能提交训练任务。') }}</v-alert>
            <div v-else class="training-project-form__field">
              <div class="training-project-form__label-row">
                <label for="training-project-quota">
                  {{ t('training_core.projectForm.fields.quota', 'GPU 配额') }} <span aria-hidden="true">*</span>
                </label>
                <div
                  class="training-project-form__quick-chips"
                  role="group"
                  :aria-label="t('training_core.projectForm.sections.quotaPresets', '快捷配额选项')"
                >
                  <v-chip
                    v-for="preset in quotaPresets"
                    :key="preset"
                    tag="button"
                    type="button"
                    size="x-small"
                    :variant="isQuotaPresetActive(preset) ? 'tonal' : 'outlined'"
                    :color="isQuotaPresetActive(preset) ? 'primary' : undefined"
                    :aria-pressed="isQuotaPresetActive(preset)"
                    :aria-label="`${preset} ${gpuHoursUnit}`"
                    :disabled="submitting"
                    :data-test="`training-project-quota-preset-${preset}`"
                    @click="selectQuotaPreset(preset)"
                  >
                    {{ preset }}
                  </v-chip>
                </div>
              </div>
              <v-text-field
                id="training-project-quota"
                :model-value="form.pool_total_gpu_hours"
                name="pool_total_gpu_hours"
                type="text"
                inputmode="decimal"
                autocomplete="off"
                density="compact"
                variant="outlined"
                persistent-placeholder
                :suffix="gpuHoursUnit"
                :placeholder="t('training_core.projectForm.placeholders.quota', '请输入配额，如 100')"
                hide-details="auto"
                required
                :disabled="submitting"
                :error="Boolean(displayQuotaError)"
                :error-messages="displayQuotaError"
                data-test="training-project-quota"
                @update:model-value="updateField('pool_total_gpu_hours', $event)"
                @blur="markTouched('pool_total_gpu_hours')"
                @keydown.enter="guardImeEnter"
              />
              <div
                v-if="isZeroQuota"
                class="training-project-form__quota-notice"
                role="status"
                data-test="quota-zero-warning"
              >
                <v-icon icon="mdi-information-outline" size="16" aria-hidden="true" />
                <span>{{ t('training_core.projectForm.warnings.zeroQuota', '当前配额为 0，创建后需先分配 GPU·小时才能提交训练任务。') }}</span>
              </div>
            </div>
          </section>

          <!-- 3. 高级与可选配置（默认折叠，降低首次创建认知负担） -->
          <details
            class="training-project-form__advanced"
            :open="advancedOpen"
            data-test="training-project-advanced"
            @toggle="onAdvancedToggle"
          >
            <summary
              class="training-project-form__advanced-toggle"
              data-test="training-project-advanced-toggle"
            >
              <span class="training-project-form__advanced-title">
                <v-icon
                  icon="mdi-chevron-right"
                  size="18"
                  class="training-project-form__advanced-chevron"
                  aria-hidden="true"
                />
                <span>{{ t('training_core.projectForm.sections.advanced', '高级与可选配置') }}</span>
              </span>
              <span class="training-project-form__advanced-right">
                <span v-if="configuredOptionalCount > 0" class="training-project-form__advanced-badge">
                  {{ t('training_core.projectForm.sections.optionalSummary', '已填写 {count} 项', { count: configuredOptionalCount }) }}
                </span>
                <span v-else class="training-project-form__advanced-hint">
                  {{ t('training_core.projectForm.sections.optionalHint', '项目标识、自动审批阈值、默认镜像') }}
                </span>
              </span>
            </summary>

            <div class="training-project-form__advanced-body">
              <div class="training-project-form__grid">
                <div class="training-project-form__field">
                  <label for="training-project-slug">
                    {{ t('training_core.projectForm.fields.slugShort', '项目标识') }}
                  </label>
                  <v-text-field
                    id="training-project-slug"
                    :model-value="form.slug"
                    name="slug"
                    density="compact"
                    variant="outlined"
                    class="training-project-form__mono-field"
                    maxlength="200"
                    :placeholder="t('training_core.projectForm.placeholders.slug', '留空自动生成，如 yolo-v11')"
                    hide-details="auto"
                    autocapitalize="none"
                    autocorrect="off"
                    spellcheck="false"
                    :disabled="submitting"
                    data-test="training-project-slug"
                    @update:model-value="updateField('slug', $event)"
                    @keydown.enter="guardImeEnter"
                  />
                </div>

                <div class="training-project-form__field">
                  <label for="training-project-threshold">
                    {{ t('training_core.projectForm.fields.autoApproveThresholdShort', '自动审批阈值') }}
                  </label>
                  <v-text-field
                    id="training-project-threshold"
                    :model-value="form.agent_auto_approve_threshold_gpu_hours"
                    name="agent_auto_approve_threshold_gpu_hours"
                    type="text"
                    inputmode="decimal"
                    autocomplete="off"
                    density="compact"
                    variant="outlined"
                    persistent-placeholder
                    :suffix="gpuHoursUnit"
                    :placeholder="t('training_core.projectForm.placeholders.autoApproveThreshold', '留空需审批，如 50')"
                    hide-details="auto"
                    :disabled="submitting"
                    :error="Boolean(displayThresholdError)"
                    :error-messages="displayThresholdError"
                    data-test="training-project-threshold"
                    @update:model-value="updateField('agent_auto_approve_threshold_gpu_hours', $event)"
                    @blur="markTouched('agent_auto_approve_threshold_gpu_hours')"
                    @keydown.enter="guardImeEnter"
                  />
                </div>
              </div>

              <div class="training-project-form__field">
                <div class="training-project-form__label-row">
                  <label for="training-project-image">
                    {{ t('training_core.projectForm.fields.defaultImageShort', '默认镜像') }}
                  </label>
                  <v-btn
                    type="button"
                    icon
                    variant="text"
                    size="x-small"
                    class="training-project-form__refresh-btn"
                    :loading="loadingImages"
                    :disabled="submitting || loadingImages"
                    :aria-label="t('training_core.projectForm.actions.refreshImages', '刷新镜像目录')"
                    data-test="training-project-image-refresh"
                    @click="loadContainerImageOptions"
                  >
                    <v-icon icon="mdi-refresh" size="16" />
                  </v-btn>
                </div>
                <v-combobox
                  id="training-project-image"
                  :model-value="form.default_image || null"
                  :items="imageOptions"
                  item-title="title"
                  item-value="value"
                  :return-object="false"
                  :hide-no-data="false"
                  :loading="loadingImages"
                  :no-data-text="imageEmptyText"
                  :placeholder="t('training_core.projectForm.placeholders.defaultImage', '选择或输入镜像引用，如 pytorch/pytorch:2.0-cuda11.8')"
                  persistent-placeholder
                  maxlength="500"
                  density="compact"
                  variant="outlined"
                  class="training-project-form__mono-field"
                  clearable
                  hide-details="auto"
                  autocapitalize="none"
                  autocorrect="off"
                  spellcheck="false"
                  :disabled="submitting"
                  data-test="training-project-image"
                  @update:model-value="updateField('default_image', $event)"
                />
                <div
                  v-if="imageCatalogError"
                  class="training-project-form__image-error"
                  role="alert"
                >
                  <span>{{ t('training_core.projectForm.hints.defaultImageLoadFailed', '镜像目录加载失败，可直接输入镜像引用') }}</span>
                  <v-btn
                    type="button"
                    size="x-small"
                    variant="text"
                    :loading="loadingImages"
                    :disabled="submitting || loadingImages"
                    data-test="training-project-image-retry"
                    @click="loadContainerImageOptions"
                  >
                    {{ t('training_core.common.actions.retry', '重试') }}
                  </v-btn>
                </div>
              </div>

              <!-- 节点组属于后端历史兼容字段；当前 Training UI 不提供节点组/集群选择能力。 -->
            </div>
          </details>
        </v-card-text>

        <v-divider />

        <v-card-actions class="training-project-form__actions">
          <v-btn
            type="button"
            variant="text"
            size="small"
            rounded="lg"
            :disabled="submitting"
            data-test="training-project-cancel"
            @click="close"
          >
            {{ t('training_core.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn
            type="submit"
            color="primary"
            variant="flat"
            size="small"
            rounded="lg"
            :loading="submitting"
            :disabled="submitting || !isValid"
            data-test="training-project-submit"
            @click="onSubmitButtonClick"
          >
            {{ t('training_core.common.actions.save', '保存') }}
          </v-btn>
        </v-card-actions>
      </form>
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

const NON_NEGATIVE_DECIMAL_PATTERN = /^\d{1,12}(\.\d{1,6})?$/
const NEGATIVE_NUMBER_PATTERN = /^-\s*\d+(\.\d+)?$/
const INVALID_PROJECT_NAME_CHARS = /[\p{C}<>]/u

const props = defineProps<{
  modelValue: boolean
  submitting: boolean
  form: TrainingProjectFormModel
  canConfigureQuota?: boolean
  quotaLoading?: boolean
  personalQuota?: { configured: boolean; unlimited: boolean; remaining_this_cycle: string | null } | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'update:form', value: TrainingProjectFormModel): void
  (event: 'submit'): void
}>()

const { t } = useTrainingI18n()
const { apiCall, httpClient } = useTrainingApi()
const form = computed(() => props.form)
const gpuHoursUnit = computed(() => t('training_core.projectForm.units.gpuHours', 'GPU·小时'))
const quotaPresets = ['10', '50', '100', '500'] as const
const imageOptions = ref<ContainerImageOption[]>([])
const loadingImages = ref(false)
const imageCatalogError = ref(false)
const advancedOpen = ref(false)
const isComposing = ref(false)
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
  const trimmed = (form.value.name || '').trim()
  if (!trimmed) return t('training_core.projectForm.validation.nameRequired', '项目名称必填')
  if (INVALID_PROJECT_NAME_CHARS.test(trimmed)) {
    return t('training_core.projectForm.validation.nameInvalidChars', '项目名称不能包含控制字符或 < > 符号')
  }
  return ''
})
const personalRemaining = computed(() => { const quota = props.personalQuota; if (!quota) return null; if (!quota.configured) return t('training_core.projectPool.quotaUnconfigured', '未配置'); if (quota.unlimited) return t('training_core.projectPool.quotaUnlimited', '无限制'); return quota.remaining_this_cycle ?? '—' })
const quotaError = computed(() => {
  if (!props.canConfigureQuota) return ''
  const raw = (form.value.pool_total_gpu_hours || '').trim()
  if (raw === '') return t('training_core.projectForm.validation.quotaRequired', 'GPU 配额必填')
  if (NEGATIVE_NUMBER_PATTERN.test(raw) || raw.startsWith('-')) {
    return t('training_core.projectForm.validation.quotaNonNegative', '配额不能为负')
  }
  if (!NON_NEGATIVE_DECIMAL_PATTERN.test(raw)) {
    return t('training_core.projectForm.validation.quotaInvalidFormat', '请输入非负数字（整数最多 12 位，小数最多 6 位）')
  }
  return ''
})
const thresholdError = computed(() => {
  const raw = (form.value.agent_auto_approve_threshold_gpu_hours || '').trim()
  if (raw === '') return ''
  if (NEGATIVE_NUMBER_PATTERN.test(raw) || raw.startsWith('-')) {
    return t('training_core.projectForm.validation.thresholdNonNegative', '自动审批阈值不能为负')
  }
  if (!NON_NEGATIVE_DECIMAL_PATTERN.test(raw)) {
    return t('training_core.projectForm.validation.thresholdInvalidFormat', '自动审批阈值应为非负数字（整数最多 12 位，小数最多 6 位）')
  }
  return ''
})
const isValid = computed(() => {
  return !props.quotaLoading && !nameError.value && !quotaError.value && !thresholdError.value
})
const isZeroQuota = computed(() => {
  const raw = (form.value.pool_total_gpu_hours || '').trim()
  return NON_NEGATIVE_DECIMAL_PATTERN.test(raw) && Number(raw) === 0
})
const configuredOptionalCount = computed(() => {
  let count = 0
  if ((form.value.slug || '').trim()) count += 1
  if ((form.value.agent_auto_approve_threshold_gpu_hours || '').trim()) count += 1
  if ((form.value.default_image || '').trim()) count += 1
  return count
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
    isComposing.value = false
    return
  }
  const hasPrefilledInvalidName = Boolean((form.value.name || '').trim()) && Boolean(nameError.value)
  const hasPrefilledInvalidQuota = Boolean(quotaError.value)
  const hasPrefilledInvalidThreshold = Boolean(thresholdError.value)
  touched.value = {
    name: hasPrefilledInvalidName,
    slug: false,
    pool_total_gpu_hours: hasPrefilledInvalidQuota,
    agent_auto_approve_threshold_gpu_hours: hasPrefilledInvalidThreshold,
    default_image: false,
    group_id: false,
    description: false,
  }
  advancedOpen.value = configuredOptionalCount.value > 0 || hasPrefilledInvalidThreshold
  void loadContainerImageOptions()
}, { immediate: true })

watch(displayThresholdError, (error) => {
  if (error) advancedOpen.value = true
})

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

/** 失焦时标记字段已交互，避免首次加载就提示错误。 */
function markTouched(key: keyof TrainingProjectFormModel): void {
  touched.value[key] = true
}

/** 判断快捷配额芯片是否与当前输入值匹配。 */
function isQuotaPresetActive(preset: string): boolean {
  const raw = (form.value.pool_total_gpu_hours || '').trim()
  return NON_NEGATIVE_DECIMAL_PATTERN.test(raw) && Number(raw) === Number(preset)
}

/** 通过快捷芯片一键填入常用 GPU 配额。 */
function selectQuotaPreset(preset: string): void {
  if (props.submitting) return
  updateField('pool_total_gpu_hours', preset)
}

/** 项目名称框回车跳至描述框，匹配 enterkeyhint="next" 并避免未设配额时误提交。 */
function onNameEnter(event: KeyboardEvent): void {
  if (event.isComposing || isComposing.value) return
  event.preventDefault()
  const nextField = document.getElementById('training-project-description')
  if (nextField instanceof HTMLElement) nextField.focus()
}

/** 中文等输入法组合期间屏蔽回车提交。 */
function guardImeEnter(event: KeyboardEvent): void {
  if (event.isComposing || isComposing.value) {
    event.preventDefault()
  }
}

/** 表单提交入口：忽略输入法组合态及 Combobox 内回车选值触发的意外提交。 */
function onFormSubmit(): void {
  if (isComposing.value) return
  const active = document.activeElement
  if (active instanceof HTMLElement && active.id === 'training-project-image') return
  submit()
}

/** 同步原生 details 折叠面板的展开状态。 */
function onAdvancedToggle(event: Event): void {
  const target = event.target
  if (target instanceof HTMLDetailsElement) {
    advancedOpen.value = target.open
  }
}

/** 同步对话框开关状态，提交中禁止关闭。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && props.submitting) return
  emit('update:modelValue', value)
}

/** 关闭弹窗；提交中禁止关闭，避免重复提交或丢失状态。 */
function close(): void {
  if (props.submitting) return
  emit('update:modelValue', false)
}

/** 处理主提交按钮点击：阻止与原生 form submit 重复触发，兼容测试桩无事件参数回调。 */
function onSubmitButtonClick(event?: Event): void {
  event?.preventDefault()
  submit()
}

/** 校验表单并通知父组件执行真实创建 API。 */
function submit(): void {
  if (!isValid.value || props.submitting || props.quotaLoading) {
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
  overflow: visible;
  white-space: normal;
}

.training-project-form__icon {
  display: inline-flex;
  flex: 0 0 28px;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 6px;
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

.training-project-form__form {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
}

.training-project-form__body {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  gap: 14px;
  padding: 16px 18px;
  overflow-y: auto;
}

.training-project-form__section {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  gap: 12px;
}

.training-project-form__surface-block {
  padding: 14px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.training-project-form__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: start;
  gap: 14px;
}

.training-project-form__field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.training-project-form__label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.training-project-form__quick-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.training-project-form__refresh-btn {
  width: 24px !important;
  height: 24px !important;
  margin-block: -3px;
}

.training-project-form__field label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

.training-project-form__field label span {
  margin-left: 3px;
  color: rgb(var(--v-theme-error));
}

.training-project-form__mono-field :deep(input:not(:placeholder-shown)) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
}

.training-project-form__mono-field :deep(input::placeholder) {
  font-family: inherit;
  font-size: 0.875rem;
}

.training-project-form__quota-notice {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid rgba(var(--v-theme-warning), 0.28);
  background: rgba(var(--v-theme-warning), 0.09);
  color: color-mix(in srgb, rgb(var(--v-theme-warning)) 72%, rgb(var(--v-theme-on-surface)));
  font-size: 12.5px;
  line-height: 1.4;
}

.training-project-form__quota-notice :deep(.v-icon) {
  flex: 0 0 auto;
  color: rgb(var(--v-theme-warning));
}

.training-project-form__advanced {
  flex-shrink: 0;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
}

.training-project-form__advanced::details-content {
  box-sizing: border-box;
  interpolate-size: allow-keywords;
  overflow: clip;
  contain: layout;
}

.training-project-form__advanced:not([open])::details-content {
  block-size: 0;
}

@media (prefers-reduced-motion: no-preference) {
  .training-project-form__advanced::details-content {
    transition: none;
  }
}

.training-project-form__advanced-toggle {
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  min-height: 42px;
  padding: 10px 14px;
  list-style: none;
  border-radius: 0;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface)));
  color: rgba(var(--v-theme-on-surface), 0.88);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
  cursor: pointer;
  user-select: none;
}

.training-project-form__advanced-toggle::-webkit-details-marker {
  display: none;
}

.training-project-form__advanced-toggle:hover {
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 48%, rgb(var(--v-theme-surface)));
}

.training-project-form__advanced-toggle:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
}

.training-project-form__advanced-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.training-project-form__advanced-chevron {
  transition: transform 0.2s ease;
}

.training-project-form__advanced[open] .training-project-form__advanced-chevron {
  transform: rotate(90deg);
}

.training-project-form__advanced-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.training-project-form__advanced-hint {
  font-size: 12px;
  font-weight: 400;
  color: rgba(var(--v-theme-on-surface), 0.54);
}

.training-project-form__advanced-badge {
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
  font-size: 11.5px;
  font-weight: 600;
}

.training-project-form__advanced-body {
  box-sizing: border-box;
  display: grid;
  gap: 14px;
  padding: 14px 16px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.training-project-form__image-error {
  display: flex;
  align-items: center;
  gap: 4px;
  color: rgb(var(--v-theme-error));
  font-size: 12.5px;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.training-project-form__actions {
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 18px;
}

@media (max-width: 640px) {
  .training-project-form__header {
    padding: 14px 16px;
  }

  .training-project-form__body {
    gap: 14px;
    padding: 16px;
  }

  .training-project-form__grid {
    grid-template-columns: 1fr;
  }

  .training-project-form__advanced-toggle {
    flex-wrap: wrap;
    row-gap: 4px;
  }

  .training-project-form__advanced-right {
    width: 100%;
    padding-inline-start: 24px;
  }

  .training-project-form__actions {
    flex-direction: column-reverse;
    padding: 12px 16px;
  }

  .training-project-form__actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
