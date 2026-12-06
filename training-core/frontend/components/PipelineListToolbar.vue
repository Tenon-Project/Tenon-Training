<script setup lang="ts">
import { computed, ref } from 'vue'
import { useDisplay } from 'vuetify'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface FilterOption { title: string; value: string }
const props = defineProps<{
  search: string; state: string; trigger: string; owner: string; loading: boolean
  stateOptions: FilterOption[]; triggerOptions: FilterOption[]; ownerOptions: FilterOption[]
}>()
const emit = defineEmits<{
  'update:search': [value: string]; 'update:state': [value: string]
  'update:trigger': [value: string]; 'update:owner': [value: string]; refresh: []
}>()
const { t } = useTrainingI18n()
const { smAndDown } = useDisplay()
const filtersOpen = ref(false)
const activeCount = computed(() => [props.state, props.trigger, props.owner].filter(value => value !== 'all').length)
const showFilters = computed(() => !smAndDown.value || filtersOpen.value)
function text(value: unknown): string { return typeof value === 'string' ? value : '' }
function filter(value: unknown): string { return typeof value === 'string' ? value : 'all' }
function reset(): void { emit('update:state', 'all'); emit('update:trigger', 'all'); emit('update:owner', 'all') }
</script>

<template>
  <div class="pipeline-list-toolbar">
    <v-text-field class="pipeline-list-toolbar__search" :model-value="search" prepend-inner-icon="mdi-magnify"
      :label="t('training_core.pipelines.searchPlaceholder')" variant="outlined" density="compact" hide-details clearable
      @update:model-value="emit('update:search', text($event))" />
    <v-badge v-if="smAndDown" class="pipeline-list-toolbar__filter-button" :model-value="activeCount > 0" :content="activeCount" color="primary">
      <v-btn icon="mdi-filter-variant" variant="text" :color="activeCount ? 'primary' : undefined"
        :aria-label="t('training_core.pipelines.filtersLabel')" :title="t('training_core.pipelines.filtersLabel')"
        :aria-expanded="filtersOpen" @click="filtersOpen = !filtersOpen" />
    </v-badge>
    <v-btn class="pipeline-list-toolbar__refresh" icon="mdi-refresh" variant="text" :loading="loading"
      :aria-label="t('training_core.common.actions.refresh')" :title="t('training_core.common.actions.refresh')" @click="emit('refresh')" />
    <v-expand-transition>
      <div v-show="showFilters" class="pipeline-list-toolbar__filters">
        <v-select :model-value="state" :items="stateOptions" item-title="title" item-value="value"
          :label="t('training_core.pipelines.stateFilter')" variant="outlined" density="compact" hide-details @update:model-value="emit('update:state', filter($event))" />
        <v-select :model-value="trigger" :items="triggerOptions" item-title="title" item-value="value"
          :label="t('training_core.pipelines.triggerMode')" variant="outlined" density="compact" hide-details @update:model-value="emit('update:trigger', filter($event))" />
        <v-select :model-value="owner" :items="ownerOptions" item-title="title" item-value="value"
          :label="t('training_core.pipelines.owner')" variant="outlined" density="compact" hide-details @update:model-value="emit('update:owner', filter($event))" />
        <v-btn v-if="smAndDown" class="pipeline-list-toolbar__reset" variant="text" :disabled="!activeCount" @click="reset">{{ t('training_core.pipelines.resetFilters') }}</v-btn>
      </div>
    </v-expand-transition>
  </div>
</template>

<style scoped>
.pipeline-list-toolbar { display: grid; grid-template-columns: minmax(200px, 1.5fr) minmax(0, 3fr) 44px; gap: 10px; align-items: center; padding: 14px 16px; border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity)); }
.pipeline-list-toolbar__search { grid-column: 1; min-width: 0; }
.pipeline-list-toolbar__refresh { grid-column: 3; grid-row: 1; width: 44px; height: 44px; }
.pipeline-list-toolbar__filters { grid-column: 2; grid-row: 1; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; min-width: 0; }
@media (max-width: 959px) {
  .pipeline-list-toolbar { grid-template-columns: minmax(0, 1fr) 44px 44px; gap: 4px; padding: 12px; }
  .pipeline-list-toolbar__filter-button { grid-column: 2; grid-row: 1; }
  .pipeline-list-toolbar__filter-button .v-btn { width: 44px; height: 44px; }
  .pipeline-list-toolbar__filters { grid-column: 1 / -1; grid-row: 2; grid-template-columns: 1fr; gap: 10px; padding-top: 10px; }
  .pipeline-list-toolbar__reset { justify-self: end; }
}
</style>
