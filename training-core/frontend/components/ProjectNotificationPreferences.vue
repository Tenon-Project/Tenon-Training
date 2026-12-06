<template>
  <section class="project-notification-preferences">
    <header class="project-notification-preferences__header">
      <div class="project-notification-preferences__heading">
        <h2 class="text-subtitle-1">{{ t('training_core.projectDetail.notifications.title') }}</h2>
        <span v-if="isDirty" class="project-notification-preferences__dirty-badge">
          {{ t('training_core.projectDetail.notifications.unsavedBadge') }}
        </span>
      </div>
    </header>
    <v-progress-linear v-if="loading" indeterminate height="2" color="primary" :aria-label="t('training_core.common.loading')" />
    <template v-else-if="state !== 'available'">
      <v-alert type="warning" variant="tonal" density="compact">
        {{ t(`training_core.projectDetail.notifications.errors.${state === 'forbidden' ? 'noPermission' : 'loadFailed'}`) }}
      </v-alert>
      <v-btn v-if="state === 'error'" class="mt-3" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-refresh" @click="load">{{ t('training_core.common.actions.retry') }}</v-btn>
    </template>
    <v-form v-else-if="draft" class="project-notification-preferences__form" @submit.prevent="save">
      <v-alert v-if="saveError" type="error" variant="tonal" density="compact" class="mb-3">
        {{ t('training_core.projectDetail.notifications.errors.saveFailed') }}
      </v-alert>

      <div class="project-notification-preferences__master">
        <v-switch v-model="draft.enabled" color="primary" density="comfortable" :disabled="saving" :label="t('training_core.projectDetail.notifications.enabled')" hide-details />
      </div>

      <div class="project-notification-preferences__groups" :class="{ 'project-notification-preferences__groups--muted': !draft.enabled }">
        <fieldset class="project-notification-preferences__group">
          <legend>{{ t('training_core.projectDetail.notifications.sections.delivery') }}</legend>
          <v-row dense>
            <v-col cols="12" sm="6">
              <div class="project-notification-preferences__field">
                <label>{{ t('training_core.projectDetail.notifications.channelsLabel') }}</label>
                <v-select
                  v-model="draft.channels"
                  :items="channelItems"
                  item-title="title"
                  item-value="value"
                  multiple
                  chips
                  closable-chips
                  :disabled="saving"
                  variant="outlined"
                  density="compact"
                  hide-details="auto"
                />
              </div>
            </v-col>
            <v-col cols="12" sm="6">
              <div class="project-notification-preferences__field">
                <label>{{ t('training_core.projectDetail.notifications.alertTypes') }}</label>
                <v-select
                  v-model="draft.alert_types"
                  :items="alertItems"
                  item-title="title"
                  item-value="value"
                  multiple
                  chips
                  closable-chips
                  :disabled="saving"
                  variant="outlined"
                  density="compact"
                  hide-details="auto"
                />
              </div>
            </v-col>
          </v-row>
        </fieldset>

        <fieldset class="project-notification-preferences__group">
          <legend>{{ t('training_core.projectDetail.notifications.sections.schedule') }}</legend>
          <v-row dense>
            <v-col cols="12" sm="4">
              <div class="project-notification-preferences__field">
                <label>{{ t('training_core.projectDetail.notifications.rateLimit') }}</label>
                <v-text-field
                  v-model.number="draft.rate_limit_seconds"
                  type="number"
                  min="60"
                  max="86400"
                  :disabled="saving"
                  :rules="[rateRule]"
                  :suffix="t('training_core.projectDetail.notifications.unitSeconds')"
                  variant="outlined"
                  density="compact"
                  hide-details="auto"
                />
              </div>
            </v-col>
            <v-col cols="6" sm="4">
              <div class="project-notification-preferences__field">
                <label>{{ t('training_core.projectDetail.notifications.quietStart') }}</label>
                <v-text-field
                  v-model="draft.quiet_hours.start"
                  :disabled="saving"
                  :rules="[timeRule]"
                  prepend-inner-icon="mdi-clock-outline"
                  :placeholder="t('training_core.projectDetail.notifications.timePlaceholder')"
                  variant="outlined"
                  density="compact"
                  hide-details="auto"
                />
              </div>
            </v-col>
            <v-col cols="6" sm="4">
              <div class="project-notification-preferences__field">
                <label>{{ t('training_core.projectDetail.notifications.quietEnd') }}</label>
                <v-text-field
                  v-model="draft.quiet_hours.end"
                  :disabled="saving"
                  :rules="[timeRule]"
                  prepend-inner-icon="mdi-clock-outline"
                  :placeholder="t('training_core.projectDetail.notifications.timePlaceholder')"
                  variant="outlined"
                  density="compact"
                  hide-details="auto"
                />
              </div>
            </v-col>
          </v-row>
        </fieldset>
      </div>
    </v-form>
    <div class="d-flex justify-end mt-4 project-notification-preferences__actions">
      <v-btn color="primary" variant="flat" size="small" rounded="lg" prepend-icon="mdi-content-save-outline" :loading="saving" :disabled="!canSave" @click="save">
        {{ t('training_core.common.actions.save') }}
      </v-btn>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, toRef, watch } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useProjectNotificationPreferences } from '../composables/useProjectNotificationPreferences.ts'
import { notificationDraft, projectAlertTypes, validQuietTime } from '../composables/projectNotificationPreferences.ts'

const props = defineProps<{ projectId: string; ready: boolean; active: boolean }>()
const emit = defineEmits<{ dirty: [boolean] }>()
const { t } = useTrainingI18n()
const { preferences, draft, state, loading, saving, saveError, load, save } = useProjectNotificationPreferences({ projectId: toRef(props, 'projectId'), ready: toRef(props, 'ready'), active: toRef(props, 'active') })
function hasUnsavedChanges(): boolean {
  if (!preferences.value || !draft.value) return false
  try { return JSON.stringify(notificationDraft(draft.value)) !== JSON.stringify(notificationDraft(preferences.value)) } catch { return true }
}
const isDirty = computed(() => hasUnsavedChanges())
defineExpose({ hasUnsavedChanges })
watch(() => hasUnsavedChanges(), value => emit('dirty', value), { immediate: true, flush: 'sync' })
const channelItems = computed(() => ['site', 'webhook'].map(value => ({ title: t(`training_core.projectDetail.notifications.channels.${value}`), value })))
const alertItems = computed(() => projectAlertTypes.map(([key, value]) => ({ title: t(`training_core.alerts.types.${key}`), value })))
const canSave = computed(() => {
  if (!props.ready || !props.active || loading.value || saving.value || state.value !== 'available' || !draft.value) return false
  try { notificationDraft(draft.value); return true } catch { return false }
})
const timeRule = (value: unknown) => validQuietTime(value) || t('training_core.projectDetail.notifications.errors.timeInvalid')
const rateRule = (value: unknown) => (Number.isSafeInteger(Number(value)) && Number(value) >= 60 && Number(value) <= 86400) || t('training_core.projectDetail.notifications.errors.rateInvalid')
</script>

<style scoped>
.project-notification-preferences {
  width: 100%;
  min-width: 0;
}

.project-notification-preferences__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  margin-bottom: 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.project-notification-preferences__heading {
  display: flex;
  align-items: center;
  gap: 8px;
}

.project-notification-preferences__dirty-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-warning), 0.14);
  color: rgb(var(--v-theme-warning));
  font-size: 11.5px;
  font-weight: 600;
}

.project-notification-preferences__header h2 {
  margin: 0;
  min-width: 0;
  overflow-wrap: anywhere;
}

.project-notification-preferences__form {
  display: grid;
  gap: 16px;
}

.project-notification-preferences__master {
  padding: 6px 14px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface)));
}

.project-notification-preferences__groups {
  display: grid;
  gap: 16px;
  transition: opacity 0.16s ease;
}

.project-notification-preferences__groups--muted {
  opacity: 0.56;
}

.project-notification-preferences__group {
  margin: 0;
  padding: 0;
  border: 0;
  display: grid;
  gap: 10px;
}

.project-notification-preferences__group legend {
  padding: 0;
  margin-bottom: 8px;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12.5px;
  font-weight: 700;
}

.project-notification-preferences__field {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.project-notification-preferences__field label {
  color: rgba(var(--v-theme-on-surface), 0.82);
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.3;
}

.project-notification-preferences__actions {
  padding-top: 14px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
}

.project-notification-preferences :deep(.v-input) { min-width: 0; }
.project-notification-preferences :deep(.v-select__selection) { max-width: 100%; }
</style>
