<script setup lang="ts">
import { computed } from 'vue'
import { useDisplay } from 'vuetify'
import type { TrainingJobListItem } from '../types/experimentDetail.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import UserIdentity from './UserIdentity.vue'
import JobStateBadge from './JobStateBadge.vue'
import ExperimentJobRowActions from './ExperimentJobRowActions.vue'
import ExperimentJobCard from './ExperimentJobCard.vue'

const props = withDefaults(defineProps<{
  jobs: TrainingJobListItem[]; selectedIds: string[]; maxSelection: number; busy: boolean; canCompare: boolean
  canArchive: (job: TrainingJobListItem) => boolean
  jobName: (job: TrainingJobListItem) => string
  hours: (value: string | number | null) => string
  time: (value: string | null) => string
  page?: number; pageSize?: number; sortBy?: string; descending?: boolean
}>(), { page: 1, pageSize: 10, sortBy: '', descending: false })
const emit = defineEmits<{ details: [id: string]; archive: [job: TrainingJobListItem]; select: [id: string]; change: [value: { page: number; pageSize: number; sortBy: string; descending: boolean }] }>()
const { t } = useTrainingI18n(), { xs } = useDisplay()
const headers = computed(() => [
  ...(props.canCompare ? [{ title: '', key: 'select', sortable: false, width: 48 }] : []),
  { title: t('training_core.experimentDetail.jobs.headers.task', '任务'), key: 'entrypoint' },
  { title: t('training_core.experimentDetail.jobs.headers.state', '状态'), key: 'state' },
  { title: t('training_core.experimentDetail.jobs.headers.submittedBy', '提交人'), key: 'submitted_by_user_id' },
  { title: t('training_core.experimentDetail.jobs.headers.estimatedGpuHours', '预估 GPU·h'), key: 'estimated_gpu_hours' },
  { title: t('training_core.experimentDetail.jobs.headers.submittedAt', '提交时间'), key: 'submitted_at' },
  { title: t('training_core.experimentDetail.jobs.headers.actions', '操作'), key: 'actions', sortable: false, width: 112 },
])
function selectionDisabled(job: TrainingJobListItem): boolean { return props.busy || (!props.selectedIds.includes(job.id) && props.selectedIds.length >= props.maxSelection) }
function select(job: TrainingJobListItem): void { if (props.canCompare && !selectionDisabled(job)) emit('select', job.id) }
function onRowClick(_event: Event, row: { item: TrainingJobListItem }): void {
  if (!props.busy && props.jobs.some(job => job.id === row.item.id)) emit('details', row.item.id)
}
const sorting = computed<Array<{ key: string; order: 'asc' | 'desc' }>>(() => props.sortBy ? [{ key: props.sortBy, order: props.descending ? 'desc' : 'asc' }] : [])
function onOptions(value: { page: number; itemsPerPage: number; sortBy: Array<{ key: string; order: 'asc' | 'desc' }> }): void {
  if (props.busy) return
  const sortBy = value.sortBy[0]?.key || '', descending = value.sortBy[0]?.order === 'desc'
  if (value.page !== props.page || value.itemsPerPage !== props.pageSize || sortBy !== props.sortBy || descending !== props.descending) {
    emit('change', { page: value.page, pageSize: value.itemsPerPage, sortBy, descending })
  }
}
</script>

<template>
  <v-data-table class="experiment-job-table sm-list-table sm-list-table--pinned-actions sm-list-table--page" :items="jobs" :headers="headers" density="comfortable" item-value="id" :mobile="false"
    :page="page" :items-per-page="pageSize" :sort-by="sorting" @update:options="onOptions" @click:row="onRowClick">
    <template v-if="xs" #item="{ item }">
      <tr class="experiment-job-table__mobile-row">
        <td :colspan="headers.length">
          <ExperimentJobCard :job="item" :name="jobName(item)" :created-at="time(item.submitted_at)"
            :time-label="t('training_core.experimentDetail.jobs.headers.submittedAt', '提交时间')"
            :secondary="`${t('training_core.experimentDetail.jobs.headers.estimatedGpuHours', '预估 GPU·h')} ${hours(item.estimated_gpu_hours)}`"
            :secondary-label="t('training_core.experimentDetail.jobs.headers.estimatedGpuHours', '预估 GPU·h')"
            :can-archive="canArchive(item)" :busy="busy" show-author :show-selection="canCompare"
            :selected="selectedIds.includes(item.id)" :selection-disabled="selectionDisabled(item)"
            @details="emit('details', item.id)" @archive="emit('archive', item)" @select="select(item)" />
        </td>
      </tr>
    </template>
    <template v-if="canCompare" #[`item.select`]="{ item }">
      <v-checkbox-btn :model-value="selectedIds.includes(item.id)" :disabled="selectionDisabled(item)"
        :aria-label="t('training_core.experimentDetail.jobs.selectForComparison', { name: jobName(item) })" @click.stop="select(item)" />
    </template>
    <template #[`item.entrypoint`]="{ item }"><v-btn class="experiment-job-table__link text-none" color="default" variant="text" size="small" :disabled="busy" :title="jobName(item)" @click.stop="emit('details', item.id)">{{ jobName(item) }}</v-btn></template>
    <template #[`item.state`]="{ item }"><JobStateBadge :state="item.state" /></template>
    <template #[`item.submitted_by_user_id`]="{ item }"><UserIdentity :user="item.submitted_by" :user-id="item.submitted_by_user_id" :show-secondary="false" /></template>
    <template #[`item.estimated_gpu_hours`]="{ item }"><span class="experiment-job-table__mono">{{ hours(item.estimated_gpu_hours) }}</span></template>
    <template #[`item.submitted_at`]="{ item }"><span class="experiment-job-table__mono">{{ time(item.submitted_at) }}</span></template>
    <template #[`item.actions`]="{ item }"><ExperimentJobRowActions :can-archive="canArchive(item)" :busy="busy" @details="emit('details', item.id)" @archive="emit('archive', item)" /></template>
  </v-data-table>
</template>

<style scoped>
.experiment-job-table :deep(thead th) {
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}
.experiment-job-table :deep(tbody tr) {
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}
.experiment-job-table :deep(tbody tr:hover) {
  background: rgba(var(--v-theme-primary), 0.045);
}
.experiment-job-table__link {
  font-weight: 600;
  color: rgb(var(--v-theme-primary)) !important;
  padding-inline: 4px !important;
}
.experiment-job-table__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.78rem;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.74);
}
@media (max-width: 599px) {
  .experiment-job-table :deep(thead) { display: none; }
  .experiment-job-table :deep(table) { width: 100%; table-layout: fixed; }
  .experiment-job-table__mobile-row > td { height: auto; padding: 14px 4px; white-space: normal; }
}
</style>
