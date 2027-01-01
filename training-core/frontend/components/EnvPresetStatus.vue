<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { EnvPresetSummary } from '../types/envPresetVersions.ts'

const props = defineProps<{ preset: EnvPresetSummary }>()
const { t } = useTrainingI18n()
const status = computed(() => props.preset.archived ? 'archived' : props.preset.status ?? 'available')
function badgeFor(value: string) {
  switch (value) {
    case 'building': return { color: 'info', icon: 'mdi-progress-clock', label: t('training_core.envPresetList.status.building', '构建中') }
    case 'failed': return { color: 'error', icon: 'mdi-alert-circle-outline', label: t('training_core.envPresetList.status.failed', '构建失败') }
    case 'not_built': return { color: 'grey', icon: 'mdi-minus-circle-outline', label: t('training_core.envPresetList.status.notBuilt', '未构建') }
    case 'archived': return { color: 'grey', icon: 'mdi-archive-outline', label: t('training_core.envPresetList.status.archived', '已归档') }
    default: return { color: 'success', icon: 'mdi-check-circle-outline', label: t('training_core.envPresetList.status.available', '可用') }
  }
}
const badge = computed(() => badgeFor(status.value))
const otherBadges = computed(() => {
  if (status.value === 'archived') return []
  const counts = props.preset.other_version_status_counts ?? {}
  return (['available', 'building', 'failed', 'not_built'] as const)
    .filter(key => key !== status.value && Number(counts[key]) > 0)
    .map(key => ({ ...badgeFor(key), key, count: Number(counts[key]) }))
})
</script>

<template>
  <div class="env-preset-status-group">
  <v-chip :color="badge.color" :prepend-icon="badge.icon" size="small" variant="tonal" class="env-preset-status" :data-status="status">
    {{ badge.label }}
  </v-chip>
  <v-chip v-for="other in otherBadges" :key="other.key" :color="other.color"
    size="x-small" variant="tonal" class="env-preset-status" :data-other-status="other.key">
    {{ t('training_core.envPresetList.status.otherVersions', '{count} 个版本 · {status}', { count: other.count, status: other.label }) }}
  </v-chip>
  </div>
</template>

<style scoped>
.env-preset-status-group {
  display: flex;
  align-items: flex-end;
  flex-direction: column;
  gap: 3px;
  flex-shrink: 0;
}
.env-preset-status {
  font-weight: 500;
}
</style>
