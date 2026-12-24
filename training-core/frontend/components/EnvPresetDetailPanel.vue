<script setup lang="ts">
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { EnvPresetSummary } from '../types/envPresetVersions.ts'
import EnvPresetVersions from './EnvPresetVersions.vue'
import EnvPresetStatus from './EnvPresetStatus.vue'
defineProps<{ preset: EnvPresetSummary; projectId: string; canWrite: boolean; canDelete: boolean; refreshKey: number; referencedJobCount: number; mobile?: boolean }>()
const emit = defineEmits<{ close: []; newVersion: [preset: EnvPresetSummary]; copyVersion: [payload: { preset: EnvPresetSummary; spec: Record<string, unknown> }]; changed: [] }>()
const { t } = useTrainingI18n()
</script>
<template>
  <section class="sm-detail-panel sm-detail-panel--scrollable">
    <header class="sm-detail-panel__header env-preset-detail__header">
      <PluginSheetHandle v-if="mobile" :label="t('training_core.sheet.close')" @close="emit('close')" />
      <div class="sm-detail-panel__heading env-preset-detail__heading">
        <PluginExpandableTitle :title="preset.name || t('training_core.common.empty')" :reset-key="preset.id" collapsible data-test="env-preset-detail-title"
          :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" />
      </div>
      <EnvPresetStatus class="env-preset-detail__status" :preset="preset" size="small" data-test="env-preset-status-chip" />
      <div class="sm-detail-panel__tools"><v-btn icon="mdi-close" variant="text" :aria-label="t('training_core.common.actions.close')" :title="t('training_core.common.actions.close')" data-test="env-preset-detail-close" @click="emit('close')" /></div>
    </header>
    <div class="sm-detail-panel__body">
      <EnvPresetVersions :preset="preset" :project-id="projectId" :can-write="canWrite" :can-delete="canDelete" :refresh-key="refreshKey" :referenced-job-count="referencedJobCount" hide-preset-title link-selection
        @new-version="emit('newVersion', $event)" @copy-version="emit('copyVersion', $event)" @changed="emit('changed')" />
    </div>
  </section>
</template>

<style scoped>
.env-preset-detail__header { align-items: center; }
.env-preset-detail__heading { flex: 1 1 0; min-inline-size: 0; }
.env-preset-detail__status { flex: 0 0 auto; }
</style>
