<template>
  <div class="sm-row-actions flex-shrink-0">
    <v-btn icon="mdi-information-outline" variant="text" :disabled="disabled" :aria-label="t('training_core.projectDetail.secrets.actions.details')" :title="t('training_core.projectDetail.secrets.actions.details')" @click="emit('details')" />
    <v-btn v-if="canManage" icon="mdi-delete-outline" color="error" variant="text" :disabled="disabled" :aria-label="t('training_core.projectDetail.common.delete')" :title="t('training_core.projectDetail.common.delete')" @click="emit('remove')" />
    <v-menu><template #activator="{ props }"><v-btn v-bind="props" icon="mdi-dots-vertical" variant="text" :disabled="disabled" :aria-label="t('training_core.jobDetail.actions.more')" :title="t('training_core.jobDetail.actions.more')" /></template><v-list density="compact"><v-list-item prepend-icon="mdi-content-copy" :disabled="disabled" :title="t('training_core.projectDetail.secrets.actions.copyReference')" @click="emit('copy')" /></v-list></v-menu>
  </div>
</template>
<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
defineProps<{ disabled: boolean; canManage: boolean }>()
const emit = defineEmits<{ details: []; remove: []; copy: [] }>()
const { t } = useTrainingI18n()
</script>
