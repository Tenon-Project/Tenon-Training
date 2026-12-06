<template>
  <section class="sm-detail-panel">
    <header class="sm-detail-panel__header">
      <PluginSheetHandle v-if="mobile" :label="t('training_core.sheet.close')" @close="emit('close')" />
      <div class="sm-detail-panel__heading d-block flex-grow-1"><div class="text-overline text-primary">{{ t('training_core.projectDetail.secrets.actions.details') }}</div><PluginExpandableTitle :title="item.name" :reset-key="item.id" collapsible :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" /><v-chip prepend-icon="mdi-lock-outline" size="small" variant="tonal">{{ t('training_core.projectDetail.secrets.referenceConfigured') }}</v-chip></div>
      <div class="sm-detail-panel__tools"><v-btn icon="mdi-close" variant="text" :aria-label="t('training_core.common.actions.close')" :title="t('training_core.common.actions.close')" @click="emit('close')" /></div>
    </header>
    <div class="sm-detail-panel__body"><dl class="project-secret-detail__facts">
      <div><dt>{{ t('training_core.projectDetail.secrets.headers.description') }}</dt><dd>{{ item.description || t('training_core.common.empty') }}</dd></div>
      <div><dt>{{ t('training_core.projectDetail.secrets.headers.maskedValue') }}</dt><dd>{{ t('training_core.projectDetail.secrets.maskedUnavailable') }}</dd></div>
      <div><dt>{{ t('training_core.projectDetail.secrets.headers.expiresAt') }}</dt><dd>{{ date(item.expires_at) }}</dd></div>
      <div><dt>{{ t('training_core.projectDetail.secrets.headers.updatedAt') }}</dt><dd>{{ date(item.updated_at) }}</dd></div>
    </dl></div>
  </section>
</template>
<script setup lang="ts">
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import type { ProjectSecretMetadata } from '../composables/projectSecrets.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatTime } from '../composables/useFormatting.ts'
defineProps<{ item: ProjectSecretMetadata; mobile: boolean }>()
const emit = defineEmits<{ close: [] }>()
const { t } = useTrainingI18n()
const date = (value: string | null) => value ? formatTime(value) : t('training_core.common.empty')
</script>
<style scoped>
.project-secret-detail__facts { margin: 0; display: grid; gap: 20px; }
.project-secret-detail__facts dt { margin-bottom: 4px; font-size: .8rem; color: rgba(var(--v-theme-on-surface), .65); }
.project-secret-detail__facts dd { margin: 0; overflow-wrap: anywhere; }
</style>
