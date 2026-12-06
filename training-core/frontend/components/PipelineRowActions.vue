<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

defineProps<{
  canWrite: boolean
  canRun: boolean
  busy: boolean
  readyToRun: boolean
}>()

const emit = defineEmits<{
  details: []
  delete: []
  run: []
}>()
const { t } = useTrainingI18n()
</script>

<template>
  <div class="sm-row-actions sm-row-actions--start pipeline-row-actions" @click.stop @keydown.enter.stop>
    <v-btn
      icon="mdi-information-outline"
      size="small"
      variant="text"
      :aria-label="t('training_core.pipelines.detail')"
      :title="t('training_core.pipelines.detail')"
      @click="emit('details')"
    />
    <v-btn
      v-if="canWrite"
      icon="mdi-delete-outline"
      size="small"
      variant="text"
      color="error"
      :disabled="busy"
      :aria-label="t('training_core.pipelines.delete')"
      :title="t('training_core.pipelines.delete')"
      @click="emit('delete')"
    />
    <v-menu v-if="canRun" location="bottom end">
      <template #activator="{ props: menuProps }">
        <v-btn
          v-bind="menuProps"
          icon="mdi-dots-vertical"
          size="small"
          variant="text"
          :aria-label="t('training_core.pipelines.actions.more')"
          :title="t('training_core.pipelines.actions.more')"
        />
      </template>
      <v-list density="compact" role="menu" min-width="180">
        <v-list-item
          role="menuitem"
          prepend-icon="mdi-play-outline"
          :title="t('training_core.pipelines.run')"
          :disabled="busy || !readyToRun"
          @click="readyToRun && !busy && emit('run')"
        />
      </v-list>
    </v-menu>
  </div>
</template>

<style scoped>
.pipeline-row-actions { flex-shrink: 0; }
</style>
