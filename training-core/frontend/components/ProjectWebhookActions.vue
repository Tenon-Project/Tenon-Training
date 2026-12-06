<template>
  <div class="sm-row-actions flex-shrink-0">
    <v-btn icon="mdi-information-outline" variant="text" :disabled="disabled" :aria-label="t('training_core.projectDetail.webhooks.actions.details')" :title="t('training_core.projectDetail.webhooks.actions.details')" @click="emit('details')" />
    <v-btn icon="mdi-delete-outline" color="error" variant="text" :disabled="disabled" :aria-label="t('training_core.projectDetail.common.delete')" :title="t('training_core.projectDetail.common.delete')" @click="emit('remove')" />
    <v-menu>
      <template #activator="{ props: menuProps }"><v-btn v-bind="menuProps" icon="mdi-dots-vertical" variant="text" :disabled="disabled" :aria-label="t('training_core.jobDetail.actions.more')" :title="t('training_core.jobDetail.actions.more')" /></template>
      <v-list density="compact"><v-list-item :disabled="disabled" :prepend-icon="enabled ? 'mdi-pause-circle-outline' : 'mdi-play-circle-outline'" :title="t(`training_core.projectDetail.webhooks.actions.${enabled ? 'disable' : 'enable'}`)" @click="emit('toggle')" /></v-list>
    </v-menu>
  </div>
</template>
<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
defineProps<{ enabled: boolean; disabled: boolean }>()
const emit = defineEmits<{ details: []; remove: []; toggle: [] }>()
const { t } = useTrainingI18n()
</script>
