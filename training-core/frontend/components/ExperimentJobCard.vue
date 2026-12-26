<script setup lang="ts">
import type { TrainingJobListItem } from '../types/experimentDetail.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import UserIdentity from './UserIdentity.vue'
import JobStateBadge from './JobStateBadge.vue'
import ExperimentJobRowActions from './ExperimentJobRowActions.vue'

withDefaults(defineProps<{
  job: TrainingJobListItem; name: string; createdAt: string; timeLabel: string
  secondary: string; secondaryLabel: string; canArchive: boolean; busy: boolean
  showAuthor?: boolean; showSelection?: boolean; selected?: boolean; selectionDisabled?: boolean
  facts?: Array<{ key: string; label: string; value: string }>; footnote?: string
}>(), { showAuthor: false, showSelection: false, selected: false, selectionDisabled: false, facts: () => [], footnote: '' })
const emit = defineEmits<{ details: []; archive: []; select: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <article class="experiment-job-card">
    <div class="experiment-job-card__heading">
      <div class="experiment-job-card__name-state">
        <button type="button" :title="name" :disabled="busy" @click="!busy && emit('details')">{{ name }}</button>
        <JobStateBadge :state="job.state" />
      </div>
      <ExperimentJobRowActions :can-archive="canArchive" :busy="busy" @details="emit('details')" @archive="emit('archive')" />
    </div>
    <div v-if="showAuthor" class="experiment-job-card__byline">
      <UserIdentity :user="job.submitted_by" :user-id="job.submitted_by_user_id" :size="20" :show-secondary="false" :title="t('training_core.experimentDetail.jobs.headers.submittedBy', '提交人')" />
      <span class="experiment-job-card__time" :title="`${timeLabel}: ${createdAt}`"><v-icon icon="mdi-clock-outline" size="14" aria-hidden="true" />{{ createdAt }}</span>
    </div>
    <dl v-if="facts.length" class="experiment-job-card__facts">
      <div v-for="fact in facts" :key="fact.key"><dt>{{ fact.label }}</dt><dd :title="fact.value">{{ fact.value }}</dd></div>
    </dl>
    <div class="experiment-job-card__footer">
      <span class="experiment-job-card__secondary" :title="`${secondaryLabel}: ${secondary}`">{{ secondary }}</span>
      <v-checkbox-btn v-if="showSelection" :model-value="selected" :disabled="busy || selectionDisabled" density="compact"
        :label="t('training_core.experimentDetail.jobs.compareSelection', '纳入对比')"
        :aria-label="t('training_core.experimentDetail.jobs.selectForComparison', '选择 {name} 进行对比', { name })" @click.stop="!busy && !selectionDisabled && emit('select')" />
      <span v-else-if="!showAuthor" class="experiment-job-card__time" :title="`${timeLabel}: ${createdAt}`"><v-icon icon="mdi-clock-outline" size="14" aria-hidden="true" />{{ createdAt }}</span>
    </div>
    <slot name="footnote"><p v-if="footnote" class="experiment-job-card__note">{{ footnote }}</p></slot>
  </article>
</template>

<style scoped>
.experiment-job-card { min-width: 0; padding: 12px 0; }
.experiment-job-card:first-child { padding-top: 4px; }
.experiment-job-card + .experiment-job-card { border-top: 1px solid rgba(var(--v-border-color), .16); }
.experiment-job-card__heading { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.experiment-job-card__name-state { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; min-width: 0; }
.experiment-job-card__name-state > button { min-width: 0; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: rgb(var(--v-theme-primary)); font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 13.5px; font-weight: 600; text-align: start; cursor: pointer; }
.experiment-job-card__name-state > button:hover { text-decoration: underline; }
.experiment-job-card__heading .sm-row-actions { flex-shrink: 0; }
.experiment-job-card__byline { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 10px; margin-block: 6px; }
.experiment-job-card__byline :deep(.training-user-identity) { min-width: 0; overflow: hidden; font-size: .75rem; }
.experiment-job-card__time { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; font-variant-numeric: tabular-nums; color: rgba(var(--v-theme-on-surface), .58); }
.experiment-job-card__facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 16px; margin: 10px 0; padding: 10px 12px; border-radius: 6px; background: rgba(var(--v-theme-surface-variant), .24); }
.experiment-job-card__facts > div { min-width: 0; }
.experiment-job-card__facts dt { margin-bottom: 2px; color: rgba(var(--v-theme-on-surface), .58); font-size: 11.5px; font-weight: 500; }
.experiment-job-card__facts dd { margin: 0; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; font-size: 13px; font-weight: 600; color: rgb(var(--v-theme-on-surface)); }
.experiment-job-card__footer { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 12px; margin-top: 8px; }
.experiment-job-card__footer .v-checkbox-btn { flex: 0 0 auto; min-height: 36px; }
.experiment-job-card__footer :deep(.v-label) { font-size: .75rem; }
.experiment-job-card__secondary { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; color: rgba(var(--v-theme-on-surface), .66); }
.experiment-job-card__note { display: inline-flex; align-items: center; gap: 6px; margin: 8px 0 0; padding: 3px 8px; border-radius: 4px; background: rgba(var(--v-theme-warning), .1); color: rgb(var(--v-theme-warning)); font-size: 11.5px; font-weight: 500; }
</style>
