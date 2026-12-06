<template>
  <v-menu location="bottom end" :close-on-content-click="false">
    <template #activator="{ props: menuProps }">
      <v-btn
        v-bind="menuProps"
        icon="mdi-filter-variant"
        variant="text"
        size="small"
        :aria-label="t('training_core.runList.aria.filters', 'Run 筛选')"
        :title="t('training_core.runList.aria.filters', 'Run 筛选')"
      />
    </template>
    <v-card min-width="260">
      <v-card-text class="training-run-filters__menu">
        <v-select
          :model-value="status"
          :items="statusOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          :label="t('training_core.runList.filters.status', '状态')"
          @update:model-value="emit('update:status', choice($event))"
        />
        <v-select
          :model-value="framework"
          :items="frameworkOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          :label="t('training_core.runList.filters.framework', '框架')"
          @update:model-value="emit('update:framework', choice($event))"
        />
        <v-btn variant="outlined" block prepend-icon="mdi-filter-remove-outline" :disabled="!hasActiveFilters" @click="emit('reset')">
          {{ t('training_core.runList.filters.reset', '重置') }}
        </v-btn>
      </v-card-text>
    </v-card>
  </v-menu>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

export interface RunFilterOption {
  title: string
  value: string
}

defineProps<{
  status: string | null
  framework: string | null
  statusOptions: RunFilterOption[]
  frameworkOptions: RunFilterOption[]
  hasActiveFilters: boolean
}>()
const emit = defineEmits<{
  'update:status': [string | null]
  'update:framework': [string | null]
  reset: []
}>()
const { t } = useTrainingI18n()
function choice(value: unknown): string | null { return typeof value === 'string' ? value : null }
</script>

<style scoped>
.training-run-filters__menu { display: grid; gap: 0.75rem; }
</style>
