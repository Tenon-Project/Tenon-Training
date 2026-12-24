<script setup lang="ts">
import { computed } from 'vue'
import { PluginExpandableTitle } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import JobStateBadge from './JobStateBadge.vue'

const props = defineProps<{
  jobId: string; name: string; state: string; archived: boolean
  submittedAt: string; duration: string
  canStop: boolean; canRetry: boolean; canClone: boolean; canArchive: boolean
  canDelete?: boolean; deleteBlockReason?: string; deleting?: boolean
  stopping: boolean; retrying: boolean; archiving: boolean; cloning?: boolean
}>()
const emit = defineEmits<{ back: []; stop: []; retry: []; clone: []; archive: []; delete: [] }>()
const { t } = useTrainingI18n()
const busy = computed(() => props.stopping || props.retrying || props.archiving || props.cloning || props.deleting)
</script>

<template>
  <header class="sm-page-header job-detail-header">
    <div class="sm-page-header__row job-detail-header__row">
      <div class="sm-row-actions">
        <v-btn
          class="job-detail-header__icon-btn"
          icon="mdi-arrow-left"
          color="default"
          variant="text"
          density="comfortable"
          rounded="lg"
          :aria-label="t('training_core.common.actions.back')"
          :title="t('training_core.common.actions.back')"
          @click="emit('back')"
        />
      </div>
      <div class="sm-page-header__identity">
        <div class="job-detail-header__title-row">
          <PluginExpandableTitle page-title :title="name" :reset-key="jobId" collapsible
            :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" />
          <JobStateBadge :state="state" />
          <v-chip v-if="archived" size="small" variant="tonal" color="grey">{{ t('training_core.jobDetail.archived') }}</v-chip>
        </div>
      </div>
    </div>
    <div v-if="canStop || canRetry || canClone || canArchive || canDelete || deleteBlockReason" class="sm-page-header__primary sm-row-actions job-detail-header__primary">
      <v-btn
        v-if="canStop"
        class="job-detail-header__action-btn"
        data-help-id="training.job.stop"
        color="error"
        variant="tonal"
        rounded="lg"
        size="small"
        prepend-icon="mdi-stop-circle-outline"
        :loading="stopping"
        :disabled="busy"
        @click="!busy && canStop && emit('stop')"
      >{{ t('training_core.jobDetail.actions.stop') }}</v-btn>
      <v-btn
        v-if="canRetry"
        class="job-detail-header__action-btn"
        color="primary"
        variant="tonal"
        rounded="lg"
        size="small"
        prepend-icon="mdi-reload"
        :loading="retrying"
        :disabled="busy"
        @click="!busy && canRetry && emit('retry')"
      >{{ t('training_core.jobDetail.actions.retry') }}</v-btn>
      <v-menu v-if="canClone || canArchive || canDelete || deleteBlockReason" location="bottom end">
        <template #activator="{ props: menuProps }">
          <v-btn
            v-bind="menuProps"
            class="job-detail-header__icon-btn job-detail-header__more-btn"
            icon="mdi-dots-vertical"
            color="default"
            variant="text"
            density="comfortable"
            rounded="lg"
            :disabled="busy"
            :aria-label="t('training_core.jobDetail.actions.more')"
            :title="t('training_core.jobDetail.actions.more')"
          />
        </template>
        <v-list density="compact" role="menu">
          <v-list-item v-if="canClone" role="menuitem" prepend-icon="mdi-content-copy" :disabled="busy" :title="t('training_core.jobDetail.actions.clone')" @click="!busy && canClone && emit('clone')" />
          <v-list-item v-if="canArchive" role="menuitem" prepend-icon="mdi-archive-outline" :disabled="busy" :title="t('training_core.jobDetail.actions.archive')" @click="!busy && canArchive && emit('archive')" />
          <v-divider v-if="(canClone || canArchive) && (canDelete || deleteBlockReason)" />
          <v-list-item v-if="canDelete || deleteBlockReason" role="menuitem" prepend-icon="mdi-delete-outline"
            :disabled="busy || !canDelete" :aria-disabled="busy || !canDelete" :title="t('training_core.jobDelete.action', '永久删除任务')" :subtitle="deleteBlockReason || undefined"
            :class="canDelete ? 'text-error' : undefined" @click="!busy && canDelete && emit('delete')" />
        </v-list>
      </v-menu>
    </div>
    <div class="sm-page-header__meta job-detail-header__meta">
      <span class="job-detail-header__meta-item">
        <span class="job-detail-header__meta-label">{{ t('training_core.jobDetail.details.submittedAt') }}</span>
        <span class="job-detail-header__meta-value">{{ submittedAt }}</span>
      </span>
      <span class="job-detail-header__meta-item">
        <span class="job-detail-header__meta-label">{{ t('training_core.jobDetail.header.duration') }}</span>
        <span class="job-detail-header__meta-value">{{ duration }}</span>
      </span>
    </div>
  </header>
</template>

<style scoped>
.job-detail-header {
  margin-bottom: 16px;
  align-items: center;
}
.job-detail-header__row {
  align-items: center;
}
.job-detail-header__title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 10px; min-width: 0; }
.job-detail-header__icon-btn {
  width: 36px !important;
  height: 36px !important;
  min-width: 36px !important;
  min-height: 36px !important;
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
}
.job-detail-header__icon-btn:hover { color: rgb(var(--v-theme-on-surface)) !important; background: rgba(var(--v-theme-on-surface), 0.08); }
.job-detail-header__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
  font-size: 0.78rem;
  color: rgba(var(--v-theme-on-surface), 0.58);
  padding-inline-start: 46px;
}
.job-detail-header__meta-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.job-detail-header__meta-item + .job-detail-header__meta-item {
  padding-inline-start: 12px;
  border-inline-start: 1px solid rgba(var(--v-border-color), 0.16);
}
.job-detail-header__meta-label { color: rgba(var(--v-theme-on-surface), 0.54); }
.job-detail-header__meta-value {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-variant-numeric: tabular-nums;
}
.job-detail-header__primary {
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.job-detail-header__action-btn {
  height: 36px !important;
  min-height: 36px !important;
  padding-inline: 14px !important;
  font-size: 0.8125rem;
  font-weight: 500;
  letter-spacing: 0;
  text-transform: none;
}
@media (max-width: 599px) {
  .job-detail-header { margin-bottom: 14px; align-items: start; }
  .job-detail-header__meta { padding-inline-start: 0; gap: 4px 10px; }
  .job-detail-header__meta-item + .job-detail-header__meta-item { padding-inline-start: 10px; }
  .job-detail-header__primary > .job-detail-header__action-btn { flex: 1; }
  .job-detail-header__more-btn { flex: 0 0 auto; }
}
</style>
