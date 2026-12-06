<template>
  <div v-if="events.length" class="training-pipeline-run-event-timeline">
    <div v-for="event in events" :key="event.id" class="training-pipeline-run-event-timeline__event">
      <div class="training-pipeline-run-event-timeline__marker"><v-icon size="16">{{ event.icon }}</v-icon></div>
      <div class="min-width-0">
        <div class="text-body-2">{{ event.label }}</div>
        <div class="text-caption text-medium-emphasis">{{ formatTime(event.time) }}</div>
      </div>
    </div>
  </div>
  <div v-else class="training-pipeline-run-event-timeline__empty">
    <v-icon size="28">mdi-timeline-alert-outline</v-icon>
    <span>{{ t('training_core.pipelines.runPage.noEvents', '暂无事件') }}</span>
  </div>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface PipelineRunEvent {
  id: string
  label: string
  time: string | null
  icon: string
}

defineProps<{ events: PipelineRunEvent[] }>()
const { t } = useTrainingI18n()

function formatTime(value: string | null): string {
  if (!value) return t('training_core.common.empty', '-')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}
</script>

<style scoped>
.training-pipeline-run-event-timeline { display: flex; flex-direction: column; gap: 10px; }
.training-pipeline-run-event-timeline__event { display: flex; align-items: flex-start; gap: 12px; }
.training-pipeline-run-event-timeline__marker { display: grid; width: 28px; height: 28px; flex: 0 0 28px; place-items: center; color: rgb(var(--v-theme-primary)); border: 1px solid rgb(var(--v-theme-outline-variant)); border-radius: 50%; background: rgb(var(--v-theme-surface-variant)); }
.training-pipeline-run-event-timeline__empty { display: flex; min-height: 110px; flex-direction: column; align-items: center; justify-content: center; gap: 8px; color: rgb(var(--v-theme-on-surface-variant)); text-align: center; }
</style>
