<template>
  <section
    v-if="modelValue"
    class="pipeline-step-config"
    :class="{ 'pipeline-step-config--mobile-editing': mobileEditing }"
    :aria-label="t('training_core.pipelines.editor.configAria')"
  >
    <header class="pipeline-step-config__header">
      <div class="pipeline-step-config__title">
        <span class="pipeline-step-config__icon"><v-icon :icon="stepIcon" size="20" aria-hidden="true" /></span>
        <div>
          <h2>{{ modelValue.name || modelValue.step_key }}</h2>
          <span class="text-caption text-medium-emphasis">{{ modelValue.step_key }}</span>
        </div>
      </div>
      <v-chip size="small" variant="tonal" :color="isConfigured ? 'success' : 'warning'">
        {{ isConfigured ? t('training_core.pipelines.editor.selectedReady') : t('training_core.pipelines.editor.selectedNeedsConfig') }}
      </v-chip>
      <v-btn
        v-if="mobileEditing"
        class="pipeline-step-config__mobile-done"
        size="small"
        variant="text"
        :aria-label="t('training_core.pipelines.editor.mobileEditDone')"
        @click="mobileEditing = false"
      >
        {{ t('training_core.pipelines.editor.mobileEditDone') }}
      </v-btn>
    </header>

    <div v-if="!mobileEditing" class="pipeline-step-config__mobile-summary" :aria-label="t('training_core.pipelines.editor.mobileSummaryAria')">
      <div v-for="row in mobileSummaryRows" :key="row.key" class="pipeline-step-config__mobile-summary-row">
        <span class="pipeline-step-config__mobile-summary-label">{{ row.label }}</span>
        <span class="pipeline-step-config__mobile-summary-value" :class="{ 'text-medium-emphasis': row.muted }">{{ row.value }}</span>
        <v-btn
          icon="mdi-pencil-outline"
          size="small"
          variant="text"
          density="comfortable"
          :disabled="!canWrite"
          :aria-label="t('training_core.pipelines.editor.mobileEditField', { field: row.label })"
          :title="t('training_core.pipelines.editor.mobileEditField', { field: row.label })"
          @click="mobileEditing = true"
        />
      </div>
    </div>

    <v-tabs v-model="tab" class="pipeline-step-config__tabs" density="compact" color="primary">
      <v-tab value="config">{{ t('training_core.pipelines.editor.configTab') }}</v-tab>
      <v-tab value="advanced">{{ t('training_core.pipelines.editor.advancedTab') }}</v-tab>
      <v-tab value="notes">{{ t('training_core.pipelines.editor.notesTab') }}</v-tab>
    </v-tabs>

    <v-window v-model="tab" :touch="false" class="pipeline-step-config__window">
      <v-window-item value="config" :transition="false" :reverse-transition="false">
        <div class="pipeline-step-config__fields">
          <v-text-field
            :model-value="modelValue.name"
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.stepName')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateStep({ name: String($event || '') })"
          />

          <v-select
            :model-value="jobSpec.env_preset_version_id || null"
            :items="environmentOptions"
            item-title="label"
            item-value="id"
            clearable
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.environment')"
            :loading="loadingReferences"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateEnvironment"
          />

          <v-select
            :model-value="jobSpec.code_snapshot_id || null"
            :items="codeSnapshotOptions"
            item-title="label"
            item-value="id"
            clearable
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.codeSnapshot')"
            :loading="loadingReferences"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateJobSpec({ code_snapshot_id: nullableText($event) })"
          />

          <v-autocomplete
            :model-value="jobSpec.dataset_version_ids || []"
            :items="datasetOptions"
            item-title="label"
            item-value="id"
            multiple
            chips
            closable-chips
            clearable
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.datasetVersions')"
            :loading="loadingReferences"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateJobSpec({ dataset_version_ids: stringList($event) })"
          />

          <v-text-field
            :model-value="jobSpec.entrypoint || ''"
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.entrypoint')"
            :placeholder="t('training_core.pipelines.editor.entrypointPlaceholder')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateJobSpec({ entrypoint: String($event || '') })"
          />

          <div class="pipeline-step-config__section-label">
            <span>{{ t('training_core.pipelines.editor.resourceConfig') }}</span>
          </div>
          <div class="pipeline-step-config__resource-grid">
            <v-select
              :model-value="gpu.vendor || null"
              :items="gpuVendorOptions"
              item-title="label"
              item-value="id"
              clearable
              variant="outlined"
              density="compact"
              :label="t('training_core.pipelines.editor.gpuVendor')"
              :loading="loadingCapacity"
              :disabled="!canWrite"
              hide-details
              @update:model-value="updateGpu({ vendor: nullableText($event) || '' })"
            />
            <v-text-field
              :model-value="gpu.count"
              type="number"
              min="1"
              :max="gpuMaximum"
              variant="outlined"
              density="compact"
              :label="t('training_core.pipelines.editor.gpuCount')"
              :disabled="!canWrite"
              hide-details
              @update:model-value="updateGpu({ count: positiveInteger($event, gpu.count) })"
            />
            <v-text-field
              :model-value="gpu.min_memory_gb"
              type="number"
              min="0"
              variant="outlined"
              density="compact"
              :label="t('training_core.pipelines.editor.minMemory')"
              :disabled="!canWrite"
              hide-details
              @update:model-value="updateGpu({ min_memory_gb: nonNegativeInteger($event) })"
            />
          </div>

          <v-text-field
            :model-value="maxRuntimeSeconds"
            type="number"
            min="1"
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.timeout')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateJobSpec({ max_runtime_seconds: positiveInteger($event, maxRuntimeSeconds) })"
          />

          <v-autocomplete
            :model-value="jobSpec.secret_refs || []"
            :items="secretOptions"
            item-title="label"
            item-value="id"
            multiple
            chips
            closable-chips
            clearable
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.secretRefs')"
            hide-details
            :loading="loadingReferences"
            :disabled="!canWrite"
            @update:model-value="updateJobSpec({ secret_refs: stringList($event) })"
          />
        </div>
      </v-window-item>

      <v-window-item value="advanced" :transition="false" :reverse-transition="false">
        <div class="pipeline-step-config__fields">
          <v-text-field
            :model-value="modelValue.retry_limit"
            type="number"
            min="0"
            max="10"
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.retryLimit')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateStep({ retry_limit: boundedInteger($event, 0, 10) })"
          />
          <v-text-field
            :model-value="jobSpec.priority ?? 0"
            type="number"
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.priority')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateJobSpec({ priority: integer($event) })"
          />
          <v-text-field
            :model-value="jobSpec.working_dir || ''"
            variant="outlined"
            density="compact"
            :label="t('training_core.pipelines.editor.workingDirectory')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateJobSpec({ working_dir: String($event || '') })"
          />
          <div class="pipeline-step-config__fact-grid">
            <div><span>{{ t('training_core.pipelines.editor.args') }}</span><strong>{{ jobSpec.args?.length || 0 }}</strong></div>
            <div><span>{{ t('training_core.pipelines.editor.envVars') }}</span><strong>{{ Object.keys(jobSpec.env_vars || {}).length }}</strong></div>
            <div><span>{{ t('training_core.pipelines.editor.inputContracts') }}</span><strong>{{ inputContracts.length }}</strong></div>
            <div><span>{{ t('training_core.pipelines.editor.outputContracts') }}</span><strong>{{ outputContracts.length }}</strong></div>
          </div>
        </div>
      </v-window-item>

      <v-window-item value="notes" :transition="false" :reverse-transition="false">
        <div class="pipeline-step-config__fields">
          <v-textarea
            :model-value="modelValue.description"
            variant="outlined"
            density="compact"
            rows="5"
            :label="t('training_core.pipelines.editor.stepDescription')"
            :disabled="!canWrite"
            hide-details
            @update:model-value="updateStep({ description: String($event || '') })"
          />
        </div>
      </v-window-item>
    </v-window>

    <section class="pipeline-step-config__outputs">
      <ArtifactOutputsEditor :model-value="jobSpec.outputs || []" :readonly="!canWrite"
        @update:model-value="updateJobSpec({ outputs: $event })" />
      <fieldset v-if="canWrite || jobSpec.inputs?.length" class="artifact-input-fields">
        <legend>{{ t('training_core.artifactDelivery.inputs') }}</legend>
        <p v-if="jobSpec.inputs?.length" class="text-caption text-medium-emphasis mb-3">
          {{ t('training_core.artifactDelivery.inputRoot') }}
        </p>
        <v-row v-for="(input, index) in jobSpec.inputs" :key="index" dense>
          <v-col cols="12" sm="6">
            <v-select :model-value="inputKey(input)" :items="inputOptions"
              :label="t('training_core.artifactDelivery.source')" :readonly="!canWrite"
              density="compact" variant="outlined" hide-details="auto"
              @update:model-value="chooseInput(index, $event)" />
          </v-col>
          <v-col cols="10" sm="5">
            <v-text-field :model-value="input.path" :label="t('training_core.artifactDelivery.path')"
              :name="`input-path-${index}`" :readonly="!canWrite" required maxlength="500"
              density="compact" variant="outlined" hide-details="auto"
              @update:model-value="updateInput(index, { path: String($event || '') })" />
          </v-col>
          <v-col v-if="canWrite" cols="2" sm="1">
            <v-btn type="button" icon="mdi-close" size="small" variant="text"
              :aria-label="t('training_core.artifactDelivery.remove')" @click="removeInput(index)" />
          </v-col>
        </v-row>
        <v-btn v-if="canWrite" type="button" size="small" variant="text" prepend-icon="mdi-plus"
          :disabled="!inputOptions.length || (jobSpec.inputs?.length || 0) >= 64" @click="addInput">
          {{ t('training_core.artifactDelivery.addInput') }}
        </v-btn>
        <p v-if="canWrite && !inputOptions.length && !jobSpec.inputs?.length" class="text-caption text-medium-emphasis mb-0">
          {{ t('training_core.artifactDelivery.noInputSources') }}
        </p>
      </fieldset>
    </section>
    <section class="pipeline-step-config__outputs" :aria-label="t('training_core.pipelines.addContract')">
      <div class="pipeline-step-config__section-heading">
        <div>
          <h3>{{ t('training_core.artifactDelivery.contracts') }}</h3>
        </div>
        <v-btn
          v-if="canWrite"
          size="small"
          variant="text"
          prepend-icon="mdi-plus"
          @click="emit('add-contract')"
        >{{ t('training_core.pipelines.addContract') }}</v-btn>
      </div>
      <div v-if="outputContracts.length" class="pipeline-step-config__chips">
        <v-chip v-for="contract in outputContracts" :key="contract.contract_id" size="small" variant="tonal" color="primary">
          {{ contract.name }}<span v-if="contract.required" class="ml-1">· {{ t('training_core.pipelines.required') }}</span>
        </v-chip>
      </div>
      <span v-else class="text-caption text-medium-emphasis">{{ t('training_core.pipelines.editor.noOutputs') }}</span>
    </section>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { PipelineGpuRequest, PipelineJobSpec, PipelineStep, PipelineStepContract } from '../types/pipeline.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import ArtifactOutputsEditor from './ArtifactOutputsEditor.vue'
import type { ArtifactInputRule } from '../types/artifactDelivery.ts'

export interface PipelineEditorOption {
  id: string
  label: string
}

const props = defineProps<{
  modelValue: PipelineStep | null
  contracts: PipelineStepContract[]
  environmentOptions: PipelineEditorOption[]
  codeSnapshotOptions: PipelineEditorOption[]
  datasetOptions: PipelineEditorOption[]
  secretOptions: PipelineEditorOption[]
  gpuVendors: PipelineEditorOption[]
  gpuMaximum: number
  loadingReferences: boolean
  loadingCapacity: boolean
  canWrite: boolean
  inputSources?: PipelineStep[]
}>()

const emit = defineEmits<{
  'update:modelValue': [value: PipelineStep]
  'add-contract': []
}>()

const { t } = useTrainingI18n()
const tab = ref<'config' | 'advanced' | 'notes'>('config')
const mobileEditing = ref(false)

const jobSpec = computed<PipelineJobSpec>(() => props.modelValue?.job_spec_json as PipelineJobSpec || {})
const inputOptions = computed(() => (props.inputSources || []).flatMap(step =>
  ((step.job_spec_json as PipelineJobSpec).outputs || []).filter(output => output.name).map(output => {
    const binding = { from_step_key: step.step_key, output_name: output.name, path: output.path }
    return { value: inputKey(binding), title: `${step.name} / ${output.name}`, binding }
  }),
))

function inputKey(input: ArtifactInputRule): string {
  return JSON.stringify([input.from_step_key, input.output_name])
}

function updateInput(index: number, changes: Partial<ArtifactInputRule>): void {
  updateJobSpec({ inputs: jobSpec.value.inputs?.map((item, position) => position === index ? { ...item, ...changes } : item) })
}

function chooseInput(index: number, value: unknown): void {
  const option = inputOptions.value.find(item => item.value === value)
  if (option) updateInput(index, option.binding)
}

function addInput(): void {
  const first = inputOptions.value[0]
  if (first) updateJobSpec({ inputs: [...(jobSpec.value.inputs || []), { ...first.binding }] })
}

function removeInput(index: number): void {
  updateJobSpec({ inputs: jobSpec.value.inputs?.filter((_, position) => position !== index) })
}
const gpu = computed<PipelineGpuRequest>(() => ({
  count: typeof jobSpec.value.gpu_request?.count === 'number' ? jobSpec.value.gpu_request.count : 1,
  kind: typeof jobSpec.value.gpu_request?.kind === 'string' ? jobSpec.value.gpu_request.kind : 'gpu',
  vendor: typeof jobSpec.value.gpu_request?.vendor === 'string' ? jobSpec.value.gpu_request.vendor : '',
  min_memory_gb: typeof jobSpec.value.gpu_request?.min_memory_gb === 'number' ? jobSpec.value.gpu_request.min_memory_gb : 0,
  mig_profile: typeof jobSpec.value.gpu_request?.mig_profile === 'string' ? jobSpec.value.gpu_request.mig_profile : undefined,
}))
const gpuVendorOptions = computed(() => {
  const options = [...props.gpuVendors]
  if (gpu.value.vendor && !options.some(option => option.id === gpu.value.vendor)) {
    options.push({ id: gpu.value.vendor, label: t('training_core.pipelines.editor.currentVendor') })
  }
  return options
})
const maxRuntimeSeconds = computed(() => typeof jobSpec.value.max_runtime_seconds === 'number' && jobSpec.value.max_runtime_seconds > 0 ? jobSpec.value.max_runtime_seconds : 3600)
const inputContracts = computed(() => props.contracts.filter(contract => contract.contract_type === 'input'))
const outputContracts = computed(() => props.contracts.filter(contract => contract.contract_type === 'output'))
const referenceLabels = computed(() => new Map([
  ...props.environmentOptions.map(option => [option.id, option.label] as const),
  ...props.codeSnapshotOptions.map(option => [option.id, option.label] as const),
  ...props.datasetOptions.map(option => [option.id, option.label] as const),
  ...props.secretOptions.map(option => [option.id, option.label] as const),
]))
function referenceValue(id: unknown): string {
  if (typeof id !== 'string' || !id.trim()) return t('training_core.pipelines.editor.mobileUnset')
  return referenceLabels.value.get(id) || t('training_core.pipelines.editor.mobileConfiguredReference')
}
const mobileSummaryRows = computed(() => {
  const datasetValues = (jobSpec.value.dataset_version_ids || [])
    .map(id => referenceValue(id))
    .filter(Boolean)
  const secretValues = (jobSpec.value.secret_refs || []).filter((id): id is string => typeof id === 'string' && Boolean(id.trim()))
  const vendorLabel = gpu.value.vendor
    ? gpuVendorOptions.value.find(option => option.id === gpu.value.vendor)?.label || gpu.value.vendor
    : ''
  const resourceValue = gpu.value.vendor
    ? t('training_core.pipelines.editor.mobileGpuValue', { vendor: vendorLabel, count: gpu.value.count, memory: gpu.value.min_memory_gb })
    : t('training_core.pipelines.editor.mobileUnset')
  return [
    { key: 'environment', label: t('training_core.pipelines.editor.environment'), value: referenceValue(jobSpec.value.env_preset_version_id), muted: !jobSpec.value.env_preset_version_id },
    { key: 'codeSnapshot', label: t('training_core.pipelines.editor.codeSnapshot'), value: referenceValue(jobSpec.value.code_snapshot_id), muted: !jobSpec.value.code_snapshot_id },
    { key: 'datasetVersions', label: t('training_core.pipelines.editor.datasetVersions'), value: datasetValues.join('、') || t('training_core.pipelines.editor.mobileNone'), muted: !datasetValues.length },
    { key: 'entrypoint', label: t('training_core.pipelines.editor.entrypoint'), value: jobSpec.value.entrypoint || t('training_core.pipelines.editor.mobileUnset'), muted: !jobSpec.value.entrypoint },
    { key: 'resourceConfig', label: t('training_core.pipelines.editor.resourceConfig'), value: resourceValue, muted: !gpu.value.vendor },
    { key: 'retryLimit', label: t('training_core.pipelines.retryLimit'), value: t('training_core.pipelines.editor.mobileRetryValue', { count: props.modelValue?.retry_limit ?? 0 }), muted: false },
    { key: 'timeout', label: t('training_core.pipelines.editor.timeout'), value: t('training_core.pipelines.editor.mobileRuntimeValue', { value: maxRuntimeSeconds.value }), muted: false },
    { key: 'secretRefs', label: t('training_core.pipelines.editor.secretRefs'), value: secretValues.length ? t('training_core.pipelines.editor.mobileSecretValue', { count: secretValues.length }) : t('training_core.pipelines.editor.mobileNone'), muted: !secretValues.length },
    { key: 'outputs', label: t('training_core.pipelines.editor.outputsTitle'), value: outputContracts.value.length ? outputContracts.value.map(contract => contract.name).join('、') : t('training_core.pipelines.editor.noOutputs'), muted: !outputContracts.value.length },
  ]
})
const isConfigured = computed(() => Boolean(
  props.modelValue
  && jobSpec.value.env_preset_version_id
  && jobSpec.value.code_snapshot_id
  && jobSpec.value.entrypoint
  && gpu.value.vendor,
))
const stepIcon = computed(() => {
  const value = `${props.modelValue?.step_key || ''} ${props.modelValue?.name || ''}`.toLocaleLowerCase()
  if (value.includes('eval') || value.includes('评估')) return 'mdi-chart-line'
  if (value.includes('data') || value.includes('数据')) return 'mdi-database-outline'
  return 'mdi-dumbbell'
})

function updateStep(changes: Partial<PipelineStep>): void {
  if (!props.modelValue) return
  emit('update:modelValue', { ...props.modelValue, ...changes })
}

function updateJobSpec(changes: Partial<PipelineJobSpec>): void {
  if (!props.modelValue) return
  emit('update:modelValue', {
    ...props.modelValue,
    job_spec_json: { ...props.modelValue.job_spec_json, ...changes },
  })
}

function updateEnvironment(value: unknown): void {
  if (!props.modelValue) return
  const next = { ...jobSpec.value }
  const id = nullableText(value)
  if (id === null) delete next.env_preset_version_id
  else next.env_preset_version_id = id
  emit('update:modelValue', { ...props.modelValue, job_spec_json: { ...next } })
}

function updateGpu(changes: Partial<PipelineGpuRequest>): void {
  updateJobSpec({ gpu_request: { ...gpu.value, ...changes } })
}

function nullableText(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : []
}

function integer(value: unknown): number {
  const number = Number(value)
  return Number.isFinite(number) ? Math.trunc(number) : 0
}

function positiveInteger(value: unknown, fallback: number): number {
  const number = integer(value)
  return number > 0 ? number : fallback
}

function nonNegativeInteger(value: unknown): number {
  return Math.max(0, integer(value))
}

function boundedInteger(value: unknown, minimum: number, maximum: number): number {
  return Math.min(maximum, Math.max(minimum, integer(value)))
}
</script>

<style scoped>
.artifact-input-fields {
  border: 0;
  min-inline-size: 0;
  padding: 0;
  margin-block-start: 1rem;
}

.artifact-input-fields legend {
  font-weight: 600;
  margin-block-end: 0.5rem;
}

.pipeline-step-config {
  display: flex;
  min-width: 0;
  flex-direction: column;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-theme-on-surface), var(--sm-card-border-opacity));
  border-radius: 12px;
}

.pipeline-step-config__header,
.pipeline-step-config__section-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.pipeline-step-config__header {
  padding: 14px;
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}

.pipeline-step-config__mobile-done,
.pipeline-step-config__mobile-summary {
  display: none;
}

.pipeline-step-config__title {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 10px;
}

.pipeline-step-config__title h2 {
  overflow: hidden;
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.95rem;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pipeline-step-config__icon {
  display: grid;
  width: 34px;
  height: 34px;
  flex: 0 0 auto;
  place-items: center;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
  border-radius: 8px;
}

.pipeline-step-config__tabs {
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}

.pipeline-step-config__window {
  min-height: 0;
}

.pipeline-step-config__fields {
  display: grid;
  gap: 9px;
  padding: 14px;
}

.pipeline-step-config__resource-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.pipeline-step-config__resource-grid > :first-child {
  grid-column: 1 / -1;
}

.pipeline-step-config__section-label {
  display: grid;
  gap: 3px;
  margin-top: 2px;
}

.pipeline-step-config__section-label span,
.pipeline-step-config__section-heading h3 {
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.82rem;
  font-weight: 700;
}

.pipeline-step-config__section-label small,
.pipeline-step-config__section-heading small {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.7rem;
  line-height: 1.35;
}

.pipeline-step-config__fact-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.pipeline-step-config__fact-grid div {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  border-radius: 8px;
}

.pipeline-step-config__fact-grid span {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.72rem;
}

.pipeline-step-config__fact-grid strong {
  color: rgb(var(--v-theme-on-surface));
}

.pipeline-step-config__outputs {
  display: grid;
  gap: 8px;
  padding: 12px 14px 14px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}

.pipeline-step-config__section-heading h3 {
  margin: 0;
}

.pipeline-step-config__section-heading > div {
  display: grid;
  min-width: 0;
  gap: 3px;
}

.pipeline-step-config__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

@media (max-width: 600px) {
  .pipeline-step-config__header {
    align-items: flex-start;
    flex-wrap: wrap;
  }

  .pipeline-step-config__mobile-done {
    display: inline-flex;
    margin-left: auto;
  }

  .pipeline-step-config:not(.pipeline-step-config--mobile-editing) .pipeline-step-config__tabs,
  .pipeline-step-config:not(.pipeline-step-config--mobile-editing) .pipeline-step-config__window,
  .pipeline-step-config:not(.pipeline-step-config--mobile-editing) .pipeline-step-config__outputs {
    display: none;
  }

  .pipeline-step-config__mobile-summary {
    display: grid;
  }

  .pipeline-step-config__mobile-summary-row {
    display: grid;
    grid-template-columns: minmax(92px, 0.7fr) minmax(0, 1.3fr) 36px;
    gap: 10px;
    align-items: start;
    min-height: 56px;
    padding: 7px 12px 7px 14px;
    border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  }

  .pipeline-step-config__mobile-summary-label {
    color: rgb(var(--v-theme-on-surface));
    font-size: 0.78rem;
    font-weight: 600;
  }

  .pipeline-step-config__mobile-summary-value {
    min-width: 0;
    color: rgb(var(--v-theme-on-surface));
    font-size: 0.78rem;
    line-height: 1.4;
    overflow-wrap: anywhere;
    white-space: normal;
  }

  .pipeline-step-config__mobile-summary-row :deep(.v-btn) {
    justify-self: end;
    align-self: center;
    color: rgb(var(--v-theme-primary));
  }

}
</style>
