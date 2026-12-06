<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

defineProps<{ canAdmin: boolean; disabled: boolean }>()
const emit = defineEmits<{ open: []; delete: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <div class="sm-row-actions" @click.stop @keydown.enter.stop>
    <v-btn icon="mdi-information-outline" variant="text" size="small" :disabled="disabled"
      :aria-label="t('training_core.modelRegistry.actions.open')"
      :title="t('training_core.modelRegistry.actions.open')" @click="!disabled && emit('open')" />
    <v-btn v-if="canAdmin" icon="mdi-delete-outline" variant="text" size="small" color="error" :disabled="disabled"
      :aria-label="t('training_core.modelRegistry.actions.delete')"
      :title="t('training_core.modelRegistry.actions.delete')" @click="!disabled && emit('delete')" />
  </div>
</template>
