<template>
  <v-dialog :model-value="modelValue" max-width="620" @update:model-value="emit('update:modelValue', $event)">
    <v-card class="report-generate-dialog__card">
      <v-card-title>{{ t('training_core.reports.generateTitle') }}</v-card-title>
      <v-card-text>
        <v-alert v-if="generateError" type="error" variant="tonal" class="mb-3">{{ generateError }}</v-alert>
        <v-alert v-if="runsError" type="warning" variant="tonal" class="mb-3">{{ runsError }}</v-alert>
        <v-text-field
          :model-value="form.title"
          :label="t('training_core.reports.formTitle')"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          required
          class="mb-3"
          @update:model-value="updateText('title', $event)"
        />
        <v-select
          :model-value="selectedRunIds"
          class="report-generate-dialog__runs mb-3"
          :items="runOptions"
          item-title="title"
          item-value="value"
          multiple
          variant="outlined"
          density="comfortable"
          :label="t('training_core.reports.formRuns')"
          hide-details="auto"
          :loading="runsLoading"
          @update:model-value="updateRuns"
        >
          <template #selection="{ item, index }">
            <div v-if="index === 0" class="report-generate-dialog__selection">
              <span class="report-generate-dialog__selection-name" :title="item.title">{{ item.title }}</span>
              <v-chip v-if="selectedRunIds.length > 1" size="x-small" variant="tonal" :title="t('training_core.runList.selection.selected', '已选 {count}', { count: selectedRunIds.length })">+{{ selectedRunIds.length - 1 }}</v-chip>
            </div>
          </template>
          <template #item="{ props: optionProps, item }">
            <v-list-item v-bind="optionProps" role="option" :subtitle="item.raw.subtitle">
              <template #prepend="{ isSelected }"><v-checkbox-btn :model-value="isSelected" :ripple="false" tabindex="-1" aria-hidden="true" @click.prevent /></template>
              <template #title><span :title="item.title" style="display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; white-space: normal; overflow-wrap: anywhere">{{ item.title }}</span></template>
            </v-list-item>
          </template>
        </v-select>
        <v-btn v-if="hasMoreRuns || runsError" variant="text" size="small" :loading="runsLoading"
          :disabled="generating" data-test="report-load-runs" @click="emit('loadRuns')">
          {{ runsError ? t('training_core.common.actions.retry') : t('training_core.reports.moreRuns') }}
        </v-btn>
        <v-text-field
          :model-value="form.metric_names_text"
          :label="t('training_core.reports.formMetricNames')"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          class="mb-3"
          @update:model-value="updateText('metric_names_text', $event)"
        />
        <v-text-field
          :model-value="form.max_points"
          type="number"
          min="1"
          max="200"
          :label="t('training_core.reports.formMaxPoints')"
          :error-messages="maxPointErrors"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          class="mb-3"
          @update:model-value="updatePoints"
        />
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" @click="emit('update:modelValue', false)">{{ t('training_core.common.actions.cancel') }}</v-btn>
        <v-btn color="primary" :disabled="!form.title.trim() || maxPointErrors.length > 0" :loading="generating" @click="emit('submit')">
          {{ t('training_core.common.actions.confirm') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { ReportGenerateForm, ReportRunOption } from '../types/experimentReports.ts'

const props = defineProps<{
  modelValue: boolean
  form: ReportGenerateForm
  selectedRunIds: string[]
  runOptions: ReportRunOption[]
  maxPointErrors: string[]
  generating: boolean
  generateError: string
  runsError: string
  runsLoading: boolean
  hasMoreRuns: boolean
}>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  'update:form': [value: ReportGenerateForm]
  'update:selectedRunIds': [value: string[]]
  submit: []
  loadRuns: []
}>()
const { t } = useTrainingI18n()

function updateText(field: 'title' | 'metric_names_text', value: unknown): void {
  const text = typeof value === 'string' ? value : ''
  emit('update:form', field === 'title'
    ? { ...props.form, title: text }
    : { ...props.form, metric_names_text: text })
}

function updatePoints(value: unknown): void {
  const points = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : Number.NaN
  emit('update:form', { ...props.form, max_points: points })
}

function updateRuns(value: unknown): void {
  const allowed = new Set(props.runOptions.map(option => option.value))
  const ids = Array.isArray(value) ? value.filter((id): id is string => typeof id === 'string' && allowed.has(id)) : []
  emit('update:selectedRunIds', [...new Set(ids)])
}
</script>

<style scoped>
.report-generate-dialog__card {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}
.report-generate-dialog__runs :deep(.v-field__input) { flex-wrap: nowrap; min-width: 0; }
.report-generate-dialog__runs :deep(.v-select__selection) { min-width: 0; max-width: 100%; }
.report-generate-dialog__selection { display: flex; align-items: center; gap: 6px; min-width: 0; max-width: 100%; }
.report-generate-dialog__selection-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.report-generate-dialog__selection :deep(.v-chip) { flex: none; }
.report-generate-dialog__card :deep(.v-btn) { text-transform: none; }
</style>
