<script setup lang="ts">
import type { TrainingExperimentDetailItem } from '../types/experimentDetail.ts'
import { PluginExpandableTitle } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import UserIdentity from './UserIdentity.vue'

defineProps<{
  experiment: TrainingExperimentDetailItem | null; loading: boolean; failed: boolean; deleting: boolean
  canReadJobs: boolean; canSubmit: boolean; canDelete: boolean; createdAt: string
  status: { color: string; icon: string; label: string }
  sources: Array<{ key: string; label: string; value: string; fullValue: string; icon: string }>
}>()
const emit = defineEmits<{ back: []; refresh: []; submit: []; delete: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <header class="sm-page-header experiment-detail-header">
    <div class="sm-page-header__row">
      <div class="sm-row-actions">
        <v-btn
          class="experiment-detail-header__icon-btn"
          icon="mdi-arrow-left"
          color="default"
          variant="text"
          density="comfortable"
          rounded="lg"
          size="small"
          :aria-label="t('training_core.experimentDetail.actions.back', '返回')"
          :title="t('training_core.experimentDetail.actions.back', '返回')"
          @click="emit('back')"
        />
      </div>
      <div class="sm-page-header__identity">
        <div class="experiment-detail-header__title-row">
          <PluginExpandableTitle page-title :title="experiment?.name || (loading ? t('training_core.common.loading', '加载中...') : t('training_core.experimentDetail.eyebrow', '实验'))"
            :collapsible="Boolean(experiment)" :reset-key="experiment?.id || ''"
            :expand-label="t('training_core.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_core.sheet.collapseTitle', '收起标题')" />
          <v-chip v-if="experiment && canReadJobs" size="small" :color="status.color" variant="tonal">
            <v-icon start :icon="status.icon" />{{ status.label }}
          </v-chip>
        </div>
      </div>
      <div class="sm-page-header__tools sm-row-actions">
        <v-btn v-if="canSubmit" class="experiment-detail-header__submit" data-help-id="training.experiment.submit-job" color="primary" variant="flat" rounded="lg" size="small" prepend-icon="mdi-play-circle-outline"
          :disabled="loading || failed || !experiment" @click="emit('submit')">{{ t('training_core.experimentDetail.actions.submitJob', '提交训练任务') }}</v-btn>
        <v-btn
          class="experiment-detail-header__icon-btn"
          icon="mdi-refresh"
          color="default"
          variant="text"
          density="comfortable"
          rounded="lg"
          size="small"
          :loading="loading"
          :disabled="deleting"
          :aria-label="t('training_core.experimentDetail.actions.refresh', '刷新')"
          :title="t('training_core.experimentDetail.actions.refresh', '刷新')"
          @click="emit('refresh')"
        />
        <v-menu v-if="canDelete" location="bottom end">
          <template #activator="{ props: menuProps }">
            <v-btn
              v-bind="menuProps"
              class="experiment-detail-header__icon-btn"
              icon="mdi-dots-vertical"
              color="default"
              variant="text"
              density="comfortable"
              rounded="lg"
              size="small"
              :disabled="loading || failed || deleting || !experiment"
              :aria-label="t('training_core.jobDetail.actions.more', '更多操作')"
              :title="t('training_core.jobDetail.actions.more', '更多操作')"
            />
          </template>
          <v-list density="compact" role="menu"><v-list-item role="menuitem" prepend-icon="mdi-delete-outline" base-color="error" :disabled="loading || failed || deleting || !experiment"
            :title="t('training_core.experimentDetail.actions.deleteExperiment', '删除实验')" @click="canDelete && !loading && !failed && !deleting && experiment && emit('delete')" /></v-list>
        </v-menu>
      </div>
    </div>
    <p v-if="experiment?.description" class="sm-page-header__summary">{{ experiment.description }}</p>
    <div v-if="experiment" class="sm-page-header__meta">
      <div class="experiment-detail-header__owner"><span>{{ t('training_core.experimentDetail.meta.owner', '所有者') }}</span><UserIdentity :user="experiment.created_by" :user-id="experiment.created_by_id" :size="24" :show-secondary="false" /></div>
      <div v-if="experiment.created_at" class="experiment-detail-header__time" :title="`${t('training_core.experimentDetail.meta.createdAt', '创建时间')}: ${createdAt}`">
        <v-icon icon="mdi-clock-outline" size="15" aria-hidden="true" /><span>{{ createdAt }}</span>
      </div>
      <div v-for="item in sources" :key="item.key" class="experiment-detail-header__source">
        <span>{{ item.label }}</span><v-chip size="small" variant="tonal" :prepend-icon="item.icon" :title="item.fullValue">{{ item.value }}</v-chip>
      </div>
    </div>

  </header>
</template>

<style scoped>
.experiment-detail-header { margin-bottom: 16px; gap: 8px; grid-template-columns: minmax(0, 1fr); }
.experiment-detail-header :deep(.sm-page-header__row) { align-items: center; flex-wrap: wrap; }
.experiment-detail-header :deep(.sm-page-header__tools) { align-items: center; margin-inline-start: auto; flex-wrap: wrap; }
.experiment-detail-header :deep(.sm-page-header__summary) { margin: 2px 0 0; font-size: 13px; color: rgba(var(--v-theme-on-surface), .68); }
.experiment-detail-header :deep(.sm-page-header__meta) { gap: 8px 18px; margin-top: 2px; }
.experiment-detail-header__icon-btn {
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}
.experiment-detail-header__icon-btn:hover {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.08);
}
.experiment-detail-header__submit {
  height: 32px !important;
  min-height: 32px !important;
  padding-inline: 14px !important;
  border-radius: var(--sm-radius, 8px) !important;
  font-size: 12.5px;
  font-weight: 600;
}
.experiment-detail-header__title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 10px; min-width: 0; }
.experiment-detail-header__eyebrow { margin: 0 0 4px; font-size: .75rem; color: rgba(var(--v-theme-on-surface), .65); }
.experiment-detail-header__owner, .experiment-detail-header__time, .experiment-detail-header__source { display: inline-flex; align-items: center; gap: 8px; min-width: 0; }
.experiment-detail-header__owner > span, .experiment-detail-header__time, .experiment-detail-header__source > span { font-size: .75rem; color: rgba(var(--v-theme-on-surface), .65); }
.experiment-detail-header__time { font-variant-numeric: tabular-nums; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
.experiment-detail-header__owner > span { flex-shrink: 0; }
.experiment-detail-header__owner :deep(.training-user-identity) { min-width: 0; overflow: hidden; }
.experiment-detail-header__source { max-width: 100%; }
.experiment-detail-header__source > span { flex-shrink: 0; }
.experiment-detail-header__source .v-chip { min-width: 0; max-width: 100%; flex-shrink: 1; }
.experiment-detail-header__source :deep(.v-chip__content) { overflow: hidden; text-overflow: ellipsis; }
@media (max-width: 599px) {
  .experiment-detail-header { margin-bottom: 16px; }
  .experiment-detail-header__eyebrow { display: none; }
  .experiment-detail-header__owner { flex: 1 1 auto; }
  .experiment-detail-header__time { flex-shrink: 0; }
}
</style>
