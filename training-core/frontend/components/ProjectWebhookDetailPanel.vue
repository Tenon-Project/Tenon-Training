<template>
  <section class="sm-detail-panel">
    <header class="sm-detail-panel__header">
      <PluginSheetHandle v-if="mobile" :label="t('training_core.sheet.close')" @close="emit('close')" />
      <div class="sm-detail-panel__heading d-block flex-grow-1">
        <div class="text-overline text-primary">{{ t('training_core.projectDetail.webhooks.actions.details') }}</div>
        <PluginExpandableTitle :title="item.name" :reset-key="item.id" collapsible :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" />
        <v-chip size="small" variant="tonal" :color="item.enabled ? 'success' : 'secondary'">{{ t(`training_core.projectDetail.webhooks.states.${item.enabled ? 'enabled' : 'disabled'}`) }}</v-chip>
      </div>
      <div class="sm-detail-panel__tools"><v-btn icon="mdi-close" variant="text" :aria-label="t('training_core.common.actions.close')" :title="t('training_core.common.actions.close')" @click="emit('close')" /></div>
    </header>
    <div class="sm-detail-panel__body">
      <dl class="project-webhook-detail__facts">
        <div><dt>{{ t('training_core.projectDetail.webhooks.headers.url') }}</dt><dd>{{ item.url }}</dd></div>
        <div><dt>{{ t('training_core.projectDetail.webhooks.headers.events') }}</dt><dd class="d-flex flex-wrap ga-1"><v-chip v-for="event in item.events" :key="event" size="small" variant="tonal">{{ eventLabel(event) }}</v-chip><span v-if="!item.events.length">{{ t('training_core.projectDetail.webhooks.allEvents') }}</span></dd></div>
        <div><dt>{{ t('training_core.projectDetail.webhooks.headers.lastDelivered') }}</dt><dd>{{ date(item.last_delivered_at) }}</dd></div>
        <div><dt>{{ t('training_core.projectDetail.webhooks.headers.failureCount') }}</dt><dd>{{ item.failure_count }}</dd></div>
        <div><dt>{{ t('training_core.projectDetail.webhooks.headers.dlqAt') }}</dt><dd>{{ date(item.dlq_at) }}</dd></div>
        <div><dt>{{ t('training_core.projectDetail.webhooks.headers.error') }}</dt><dd>{{ item.last_error || t('training_core.common.empty') }}</dd></div>
      </dl>
    </div>
  </section>
</template>
<script setup lang="ts">
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import type { ProjectWebhook } from '../composables/projectWebhooks.ts'
import { projectAlertTypes } from '../composables/projectNotificationPreferences.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatTime } from '../composables/useFormatting.ts'
defineProps<{ item: ProjectWebhook; mobile: boolean }>()
const emit = defineEmits<{ close: [] }>()
const { t } = useTrainingI18n()
const eventLabel = (value: string) => t(`training_core.alerts.types.${projectAlertTypes.find(item => item[1] === value)![0]}`)
const date = (value: string | null) => value ? formatTime(value) : t('training_core.common.empty')
</script>
<style scoped>
.project-webhook-detail__facts { margin: 0; display: grid; gap: 20px; }
.project-webhook-detail__facts dt { font-size: .8rem; color: rgba(var(--v-theme-on-surface), .65); margin-bottom: 4px; }
.project-webhook-detail__facts dd { margin: 0; overflow-wrap: anywhere; }
</style>
