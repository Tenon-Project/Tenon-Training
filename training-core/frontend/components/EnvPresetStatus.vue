<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { EnvPresetSummary } from '../types/envPresetVersions.ts'

const props = defineProps<{ preset: EnvPresetSummary }>()
const { t } = useTrainingI18n()
const status = computed(() => props.preset.archived ? 'archived' : props.preset.status ?? 'available')
const badge = computed(() => {
  switch (status.value) {
    case 'building': return { color: 'info', label: t('training_core.envPresetList.status.building', '构建中') }
    case 'failed': return { color: 'error', label: t('training_core.envPresetList.status.failed', '构建失败') }
    case 'not_built': return { color: 'grey', label: t('training_core.envPresetList.status.notBuilt', '未构建') }
    case 'archived': return { color: 'grey', label: t('training_core.envPresetList.status.archived', '已归档') }
    default: return { color: 'success', label: t('training_core.envPresetList.status.available', '可用') }
  }
})
</script>

<template>
  <v-chip :color="badge.color" variant="tonal" :data-status="status">{{ badge.label }}</v-chip>
</template>
