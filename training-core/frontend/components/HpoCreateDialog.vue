<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { HpoCreatePayload, HpoExperimentOption, HpoSearchSpaceSpec } from '../types/hpo.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import HpoTemplateResources from './HpoTemplateResources.vue'
type HpoParameterType = 'double' | 'log' | 'int' | 'categorical'
interface HpoParameterRow { key: number; name: string; type: HpoParameterType; min: number; max: number; values: string }
const props = defineProps<{ modelValue: boolean; projectId: string; experiments: HpoExperimentOption[]; experimentsLoading: boolean; experimentsError: string; creating: boolean; error: string; canWrite: boolean; canReadEnvironment?: boolean; resetVersion: number }>()
const emit = defineEmits<{ 'update:modelValue': [value: boolean]; submit: [payload: HpoCreatePayload]; 'retry-experiments': [] }>()
const { t } = useTrainingI18n()
const nextParameterKey = ref(1)
function initialForm() {
  return { name: '', experiment_id: '', strategy: 'random', objective_metric: 'loss', direction: 'minimize',
    max_trials: 10, max_concurrent_trials: 1,
    parameters: [{ key: nextParameterKey.value++, name: 'learning_rate', type: 'double' as HpoParameterType, min: 0.0001, max: 0.1, values: '' }],
    working_dir: '', gpu_vendor: '', gpu_model: '',
    entrypoint: 'python train.py', gpu_count: 1, asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100 }
}
const form = ref(initialForm())
const resourceSelection = ref({ environment: '' })
const resourcesAvailable = ref(false)
const experimentOptions = computed(() => props.experiments.map(experiment => ({ title: experiment.name, value: experiment.id })))
const gpuCountOptions = [1, 2, 4, 8]
const parameterTypes = computed(() => [
  { title: t('training_core.hpo.parameterTypes.double', '连续值'), value: 'double' },
  { title: t('training_core.hpo.parameterTypes.log', '对数连续值'), value: 'log' },
  { title: t('training_core.hpo.parameterTypes.int', '整数'), value: 'int' },
  { title: t('training_core.hpo.parameterTypes.categorical', '离散值'), value: 'categorical' },
])
const strategyOptions = computed(() => ['random', 'grid', 'asha'].map(value => ({ value, title: strategyLabel(value) })))
const directionOptions = computed(() => ['minimize', 'maximize'].map(value => ({ value, title: directionLabel(value) })))

function integerError(value: number, min: number, max: number): string {
  return Number.isInteger(value) && value >= min && value <= max ? '' : t('training_core.hpo.validation.integerRange', '请输入 {min}–{max} 范围内的整数', { min, max })
}
const trialError = computed(() => integerError(form.value.max_trials, 1, 500))
const concurrentError = computed(() => integerError(form.value.max_concurrent_trials, 1, 20)
  || (form.value.max_concurrent_trials > form.value.max_trials ? t('training_core.hpo.validation.concurrentLimit', '并发数不能超过 Trial 数量') : ''))
const ashaErrors = computed(() => [integerError(form.value.asha_num_rungs, 1, 20), integerError(form.value.asha_divisor, 2, 100), integerError(form.value.asha_rung_interval, 1, 10000000)])
const canCreate = computed(() => props.canWrite && resourcesAvailable.value && Boolean(resourceSelection.value.environment) && !props.creating && Boolean(form.value.name.trim()) && props.experiments.some(item => item.id === form.value.experiment_id) && Boolean(form.value.entrypoint.trim())
  && (!form.value.gpu_model.trim() || Boolean(form.value.gpu_vendor.trim()))
  && !trialError.value && !concurrentError.value && (form.value.strategy !== 'asha' || ashaErrors.value.every(error => !error))
  && form.value.parameters.length > 0 && form.value.parameters.length <= 50 && form.value.parameters.every(parameterIsValid))
function usesRange(type: HpoParameterType): boolean { return type === 'double' || type === 'log' || type === 'int' }
function parameterNameError(parameter: HpoParameterRow): string {
  const name = parameter.name.trim()
  if (!name || name.length > 160) return t('training_core.hpo.validation.parameterName', '参数名须为 1–160 个字符')
  return form.value.parameters.filter(item => item.name.trim() === name).length > 1 ? t('training_core.hpo.validation.duplicateParameter', '参数名不能重复') : ''
}
function parameterValueError(parameter: HpoParameterRow): string {
  if (usesRange(parameter.type)) return Number.isFinite(parameter.min) && Number.isFinite(parameter.max) && parameter.min <= parameter.max ? '' : t('training_core.hpo.validation.range', '请填写有效范围，最小值不能大于最大值')
  const count = parameter.values.split(',').map(value => value.trim()).filter(Boolean).length
  return count >= 1 && count <= 100 ? '' : t('training_core.hpo.validation.choices', '请填写 1–100 个候选值，以逗号分隔')
}
function parameterIsValid(parameter: HpoParameterRow): boolean {
  return !parameterNameError(parameter) && !parameterValueError(parameter)
}
function toSearchSpaceSpec(parameter: HpoParameterRow): HpoSearchSpaceSpec {
  if (usesRange(parameter.type)) return { type: parameter.type, minval: parameter.min, maxval: parameter.max }
  return { type: 'categorical', vals: parameter.values.split(',').map(value => value.trim()).filter(Boolean) }
}
function addParameter(): void { if (form.value.parameters.length < 50) form.value.parameters.push({ key: nextParameterKey.value++, name: '', type: 'double', min: 0, max: 1, values: '' }) }
function removeParameter(index: number): void { form.value.parameters.splice(index, 1) }

function strategyLabel(value: string): string { return t(`training_core.hpo.strategies.${value}`, t('training_core.hpo.strategies.unknown', '搜索策略')) }
function directionLabel(value: string): string { return t(`training_core.hpo.directions.${value}`, t('training_core.hpo.directions.unknown', '优化方向')) }
function updateOpen(value: boolean): void { if (!props.creating) emit('update:modelValue', value) }
function requestClose(): void { updateOpen(false) }
function submit(): void {
  if (!canCreate.value) return
  emit('submit', { experiment_id: form.value.experiment_id, name: form.value.name, strategy: form.value.strategy,
    objective_metric: form.value.objective_metric, direction: form.value.direction,
    max_trials: form.value.max_trials, max_concurrent_trials: form.value.max_concurrent_trials,
    search_space: Object.fromEntries(form.value.parameters.map(parameter => [parameter.name.trim(), toSearchSpaceSpec(parameter)])),
    job_template: {
      entrypoint: form.value.entrypoint.trim(), env_preset_version_id: resourceSelection.value.environment,
      ...(form.value.working_dir.trim() ? { working_dir: form.value.working_dir.trim() } : {}),
      gpu_request: {
        count: form.value.gpu_count, kind: 'gpu',
        ...(form.value.gpu_vendor.trim() ? { vendor: form.value.gpu_vendor.trim() } : {}),
        ...(form.value.gpu_model.trim() ? { model: form.value.gpu_model.trim() } : {}),
      },
    },
    asha_num_rungs: form.value.strategy === 'asha' ? form.value.asha_num_rungs : 3,
    asha_divisor: form.value.strategy === 'asha' ? form.value.asha_divisor : 4,
    asha_rung_interval: form.value.strategy === 'asha' ? form.value.asha_rung_interval : 100 })
}
watch([() => props.projectId, () => props.resetVersion], () => { form.value = initialForm(); resourceSelection.value = { environment: '' }; resourcesAvailable.value = false })
watch(() => props.modelValue, () => { resourceSelection.value = { environment: '' }; resourcesAvailable.value = false })
</script>

<template>
    <v-dialog :model-value="modelValue" @update:model-value="updateOpen" :persistent="creating" max-width="980" scrollable>
      <v-card class="training-hpo__create-card">
        <v-card-title>{{ t('training_core.hpo.createTitle', '创建 HPO Study') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="error" type="error" variant="tonal" density="compact" class="mb-3">{{ error }}</v-alert>
          <v-text-field v-model="form.name" maxlength="200" :label="t('training_core.hpo.formName', 'Study 名称')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          <v-select v-model="form.experiment_id" :items="experimentOptions" item-title="title" item-value="value" :label="t('training_core.hpo.formExperiment', '实验')" :loading="experimentsLoading" :disabled="experimentsLoading || !experimentOptions.length" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          <v-alert v-if="experimentsError" type="error" variant="tonal" density="compact" class="mb-3">
            <div class="d-flex align-center justify-space-between ga-2 flex-wrap">
              <span>{{ experimentsError }}</span>
              <v-btn variant="text" :loading="experimentsLoading" :disabled="creating || experimentsLoading" @click="emit('retry-experiments')">{{ t('training_core.common.actions.retry') }}</v-btn>
            </div>
          </v-alert>
          <v-alert v-else-if="!experimentsLoading && !experimentOptions.length" type="info" variant="tonal" density="compact" class="mb-3">{{ t('training_core.hpo.noExperiments', '请先在项目中创建实验，再创建 HPO Study。') }}</v-alert>
          <v-select v-model="form.strategy" :items="strategyOptions" item-title="title" item-value="value" :label="t('training_core.hpo.formStrategy', '搜索策略')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          <div class="training-hpo__form-grid">
            <v-text-field v-model="form.objective_metric" :label="t('training_core.hpo.formObjective', '优化指标')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
            <v-select v-model="form.direction" :items="directionOptions" item-title="title" item-value="value" :label="t('training_core.hpo.formDirection', '方向')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          </div>
          <div class="training-hpo__form-grid">
            <v-text-field v-model.number="form.max_trials" type="number" :error-messages="trialError" :label="t('training_core.hpo.formMaxTrials', '最大 Trial 数')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
            <v-text-field v-model.number="form.max_concurrent_trials" type="number" :error-messages="concurrentError" :label="t('training_core.hpo.formMaxConcurrent', '最大并发')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          </div>
          <h3 class="text-subtitle-2 mb-2">{{ t('training_core.hpo.searchSpace', '搜索空间') }}</h3>
          <div class="hpo-parameters">
            <div v-for="(parameter, index) in form.parameters" :key="parameter.key" class="hpo-parameter-row">
              <v-text-field v-model="parameter.name" class="hpo-parameter-row__name" :error-messages="parameterNameError(parameter)" :label="t('training_core.hpo.parameterName', '参数名')" variant="outlined" density="comfortable" hide-details="auto" required />
              <v-select v-model="parameter.type" class="hpo-parameter-row__type" :items="parameterTypes" item-title="title" item-value="value" :label="t('training_core.hpo.parameterType', '类型')" variant="outlined" density="comfortable" hide-details="auto" required />
              <div class="hpo-parameter-row__values">
                <div v-if="usesRange(parameter.type)" class="training-hpo__range-fields">
                  <v-text-field v-model.number="parameter.min" type="number" :error="Boolean(parameterValueError(parameter))" :aria-describedby="parameterValueError(parameter) ? `hpo-range-error-${parameter.key}` : undefined" :label="t('training_core.hpo.minimum', '最小值')" variant="outlined" density="comfortable" required hide-details />
                  <v-text-field v-model.number="parameter.max" type="number" :error="Boolean(parameterValueError(parameter))" :aria-describedby="parameterValueError(parameter) ? `hpo-range-error-${parameter.key}` : undefined" :label="t('training_core.hpo.maximum', '最大值')" variant="outlined" density="comfortable" required hide-details />
                  <div v-if="parameterValueError(parameter)" :id="`hpo-range-error-${parameter.key}`" class="training-hpo__range-error text-caption text-error" role="alert">{{ parameterValueError(parameter) }}</div>
                </div>
                <v-text-field v-else v-model="parameter.values" :error-messages="parameterValueError(parameter)" :label="t('training_core.hpo.parameterValues', '范围或候选值')" variant="outlined" density="comfortable" hide-details="auto" required />
              </div>
              <v-btn class="hpo-parameter-row__remove" color="error" icon="mdi-delete-outline" variant="text" size="small" :aria-label="t('training_core.hpo.removeParameter', '移除参数')" :title="t('training_core.hpo.removeParameter', '移除参数')" :disabled="form.parameters.length === 1" @click="removeParameter(index)" />
            </div>
          </div>
          <v-btn variant="text" density="comfortable" prepend-icon="mdi-plus" class="mb-3" :disabled="form.parameters.length >= 50" @click="addParameter">{{ t('training_core.hpo.addParameter', '添加参数') }}</v-btn>
          <h3 class="text-subtitle-2 mb-2">{{ t('training_core.hpo.jobConfiguration', '任务配置') }}</h3>
          <HpoTemplateResources v-if="modelValue" :key="`${projectId}:${resetVersion}`" :project-id="projectId" :can-read-environment="Boolean(canReadEnvironment)" :busy="creating" @selection="resourceSelection = $event" @available="resourcesAvailable = $event" />
          <div class="training-hpo__form-grid training-hpo__form-grid--entrypoint">
            <v-text-field v-model="form.entrypoint" :label="t('training_core.hpo.entrypoint', '启动入口')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
            <v-select v-model.number="form.gpu_count" :items="gpuCountOptions" :label="t('training_core.hpo.trialGpuCount', '每 Trial GPU 数量')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          </div>
          <details class="mb-3">
            <summary class="mb-2">{{ t('training_core.hpo.advancedRuntime', '高级运行设置') }}</summary>
            <v-text-field v-model="form.working_dir" :label="t('training_core.hpo.workingDirectory', '工作目录（留空使用默认目录）')" maxlength="500" variant="outlined" density="comfortable" hide-details="auto" class="mb-3" />
            <div class="training-hpo__form-grid">
              <v-text-field v-model="form.gpu_vendor" :label="t('training_core.hpo.gpuVendor', 'GPU 厂商（默认自动匹配）')" maxlength="32" :error-messages="form.gpu_model.trim() && !form.gpu_vendor.trim() ? t('training_core.hpo.vendorRequired', '指定型号时请同时填写厂商') : ''" variant="outlined" density="comfortable" hide-details="auto" />
              <v-text-field v-model="form.gpu_model" :label="t('training_core.hpo.gpuModel', 'GPU 型号（可选）')" maxlength="256" variant="outlined" density="comfortable" hide-details="auto" />
            </div>
          </details>
          <div v-if="form.strategy === 'asha'" class="training-hpo__form-grid training-hpo__form-grid--asha">
            <v-text-field v-model.number="form.asha_num_rungs" type="number" :error-messages="ashaErrors[0]" :label="t('training_core.hpo.ashaRungs', 'Rungs')" variant="outlined" density="comfortable" hide-details="auto" required />
            <v-text-field v-model.number="form.asha_divisor" type="number" :error-messages="ashaErrors[1]" :label="t('training_core.hpo.ashaDivisor', 'Divisor')" variant="outlined" density="comfortable" hide-details="auto" required />
            <v-text-field v-model.number="form.asha_rung_interval" type="number" :error-messages="ashaErrors[2]" :label="t('training_core.hpo.ashaInterval', 'Rung interval')" variant="outlined" density="comfortable" hide-details="auto" required />
          </div>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text"  :disabled="creating" @click="requestClose()">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn variant="tonal" color="primary" :loading="creating" :disabled="!canCreate" @click="submit">{{ t('training_core.common.actions.confirm', '确认') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
</template>

<style scoped>
.training-hpo__form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; gap: 12px; }
.training-hpo__form-grid--entrypoint { grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); }
.training-hpo__form-grid--asha { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.training-hpo__range-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; column-gap: 12px; row-gap: 4px; }
.training-hpo__range-error { grid-column: 1 / -1; padding-inline: 12px; }
.hpo-parameter-row { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr) minmax(0, 2fr) auto; align-items: start; gap: 12px; padding-block: 12px; }
.hpo-parameter-row + .hpo-parameter-row { border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.hpo-parameter-row > * { min-width: 0; }
.hpo-parameter-row__remove { margin-top: 2px; }

:deep(.v-btn) { text-transform: none !important; }
@media (max-width: 699px) {
 .hpo-parameter-row { grid-template-columns: minmax(0, 1fr) auto; }
 .hpo-parameter-row__name { grid-column: 1; grid-row: 1; }
 .hpo-parameter-row__remove { grid-column: 2; grid-row: 1; }
 .hpo-parameter-row__type, .hpo-parameter-row__values { grid-column: 1 / -1; }
}
@media (max-width: 599px) {
 .training-hpo__form-grid--entrypoint, .training-hpo__form-grid--asha { grid-template-columns: 1fr; gap: 0; }
}
</style>
