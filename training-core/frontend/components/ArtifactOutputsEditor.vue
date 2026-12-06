<template>
  <fieldset class="artifact-output-fields">
    <legend>{{ t('training_core.artifactDelivery.outputs') }}</legend>
    <p v-if="modelValue.length" class="text-caption text-medium-emphasis mb-3">
      {{ t('training_core.artifactDelivery.outputRoot') }}
    </p>
    <v-row v-for="(item, index) in modelValue" :key="index" dense align="start">
      <v-col cols="12" sm="4">
        <v-text-field :model-value="item.name" :label="t('training_core.artifactDelivery.name')"
          :name="`output-name-${index}`" maxlength="64" :readonly="readonly" required hide-details="auto"
          density="compact" variant="outlined" @update:model-value="update(index, { name: String($event || '') })" />
      </v-col>
      <v-col cols="12" sm="4">
        <v-text-field :model-value="item.path" :label="t('training_core.artifactDelivery.path')"
          :name="`output-path-${index}`" maxlength="500" :readonly="readonly" required hide-details="auto"
          density="compact" variant="outlined" @update:model-value="update(index, { path: String($event || '') })" />
      </v-col>
      <v-col cols="8" sm="3">
        <v-select :model-value="item.type" :items="typeOptions" :label="t('training_core.artifactDelivery.type')"
          :readonly="readonly" density="compact" variant="outlined" hide-details
          @update:model-value="update(index, { type: $event })" />
      </v-col>
      <v-col v-if="!readonly" cols="4" sm="1">
        <v-btn type="button" icon="mdi-close" size="small" color="default" variant="text" density="compact" rounded="lg"
          :aria-label="t('training_core.artifactDelivery.remove')" @click="remove(index)" />
      </v-col>
      <v-col cols="12">
        <v-checkbox :model-value="item.required" :readonly="readonly" hide-details density="compact"
          :label="t('training_core.artifactDelivery.required')" @update:model-value="update(index, { required: $event === true })" />
      </v-col>
    </v-row>
    <v-btn v-if="!readonly" type="button" size="small" color="default" variant="tonal" rounded="lg" class="mt-1" prepend-icon="mdi-plus"
      :disabled="modelValue.length >= 64" @click="add">
      {{ t('training_core.artifactDelivery.addOutput') }}
    </v-btn>
  </fieldset>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { artifactOutputTypes, type ArtifactOutputRule } from '../types/artifactDelivery.ts'

const props = defineProps<{ modelValue: ArtifactOutputRule[]; readonly?: boolean }>()
const emit = defineEmits<{ 'update:modelValue': [rules: ArtifactOutputRule[]] }>()
const { t } = useTrainingI18n()
const typeOptions = computed(() => artifactOutputTypes.map(value => ({
  value, title: t(`training_core.artifactDelivery.types.${value}`),
})))

function update(index: number, changes: Partial<ArtifactOutputRule>) {
  emit('update:modelValue', props.modelValue.map((item, position) => position === index ? { ...item, ...changes } : item))
}

function add() {
  emit('update:modelValue', [...props.modelValue, { name: '', path: '', type: 'other', required: true }])
}

function remove(index: number) {
  emit('update:modelValue', props.modelValue.filter((_, position) => position !== index))
}
</script>

<style scoped>
.artifact-output-fields {
  border: 0;
  min-inline-size: 0;
  padding: 0;
}

.artifact-output-fields legend {
  font-weight: 600;
  margin-block-end: 0.5rem;
}
</style>
