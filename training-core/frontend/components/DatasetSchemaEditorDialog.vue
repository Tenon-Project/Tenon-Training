<template>
  <v-dialog :model-value="modelValue" max-width="800" @update:model-value="emit('update:modelValue', $event)">
    <v-card>
      <v-card-title>{{ t('training_core.datasetGovernance.schema.set') }}</v-card-title>
      <v-card-text>
        <div class="schema-editor__heading">
          <div>
            <div class="text-subtitle-2">{{ t('training_core.datasetGovernance.schema.fields.title') }}</div>
          </div>
          <v-btn size="small" variant="tonal" prepend-icon="mdi-plus" :disabled="loading" @click="addField">{{ t('training_core.datasetGovernance.schema.fields.add') }}</v-btn>
        </div>
        <v-alert v-if="error" type="error" variant="tonal" density="compact" class="mb-3">{{ error }}</v-alert>
        <div v-for="(field, index) in fields" :key="index" class="schema-editor__row">
          <v-text-field :model-value="field.name" :disabled="loading" density="compact" variant="outlined" hide-details :label="t('training_core.datasetGovernance.schema.fields.name')" @update:model-value="updateField(index, { name: String($event ?? '') })" />
          <v-text-field :model-value="field.type" :disabled="loading" density="compact" variant="outlined" hide-details :label="t('training_core.datasetGovernance.schema.fields.type')" @update:model-value="updateField(index, { type: String($event ?? '') })" />
          <v-checkbox :model-value="field.nullable" :disabled="loading" density="compact" hide-details :label="t('training_core.datasetGovernance.schema.fields.nullable')" @update:model-value="updateField(index, { nullable: $event === true })" />
          <v-btn icon="mdi-delete-outline" :disabled="loading" size="small" variant="text" color="error" :aria-label="t('training_core.datasetGovernance.schema.fields.remove')" @click="removeField(index)" />
        </div>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" @click="emit('update:modelValue', false)">{{ t('training_core.datasetGovernance.actions.close') }}</v-btn>
        <v-btn color="primary" :loading="loading" @click="emit('save')">{{ t('training_core.datasetGovernance.schema.set') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { DatasetSchemaField } from '../types/datasetSchema.ts'

const props = defineProps<{ modelValue: boolean; fields: DatasetSchemaField[]; loading: boolean; error: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: boolean]; 'update:fields': [fields: DatasetSchemaField[]]; save: [] }>()
const { t } = useTrainingI18n()
function updateField(index: number, change: Partial<DatasetSchemaField>): void {
  if (props.loading) return
  emit('update:fields', props.fields.map((field, position) => position === index ? { ...field, ...change } : field))
}
function addField(): void {
  if (!props.loading) emit('update:fields', [...props.fields, { name: '', type: 'string', nullable: true }])
}
function removeField(index: number): void {
  if (!props.loading) emit('update:fields', props.fields.filter((_, position) => position !== index))
}
</script>

<style scoped>
.schema-editor__heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.schema-editor__heading > div { min-width: 0; }
.schema-editor__heading .v-btn { flex-shrink: 0; }
.schema-editor__row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto auto; align-items: start; gap: 8px; margin-bottom: 12px; }
@media (max-width: 600px) {
  .schema-editor__heading { align-items: flex-start; flex-wrap: wrap; }
  .schema-editor__row { grid-template-columns: minmax(0, 1fr) auto; }
  .schema-editor__row > :nth-child(-n+2) { grid-column: 1 / -1; }
}
</style>
