<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { EnvPresetSummary } from '../types/envPresetVersions.ts'

const props = defineProps<{ preset: EnvPresetSummary }>()
const { t } = useTrainingI18n()
const status = computed(() => props.preset.archived ? 'archived' : props.preset.status ?? 'available')
const badge = computed(() => {
  switch (status.value) {
    case 'building': return { color: 'info', icon: 'mdi-progress-clock', label: t('training_core.envPresetList.status.building', '构建中') }
    case 'failed': return { color: 'error', icon: 'mdi-alert-circle-outline', label: t('training_core.envPresetList.status.failed', '构建失败') }
    case 'not_built': return { color: 'grey', icon: 'mdi-minus-circle-outline', label: t('training_core.envPresetList.status.notBuilt', '未构建') }
    case 'archived': return { color: 'grey', icon: 'mdi-archive-outline', label: t('training_core.envPresetList.status.archived', '已归档') }
    default: return { color: 'success', icon: 'mdi-check-circle-outline', label: t('training_core.envPresetList.status.available', '可用') }
  }
})
</script>

<template>
  <v-chip :color="badge.color" :prepend-icon="badge.icon" size="small" variant="tonal" class="env-preset-status" :data-status="status">
    {{ badge.label }}
  </v-chip>
</template>

<style scoped>
.env-preset-status {
  font-weight: 500;
}
</style>
