<script setup lang="ts">
import { computed } from 'vue'
import { useDisplay } from 'vuetify'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import UserIdentity, { type UserIdentitySnapshot } from './UserIdentity.vue'
import JobStateBadge from './JobStateBadge.vue'

export interface ProjectActivityItem {
  id: string
  name?: string | null
  entrypoint?: string | null
  description?: string | null
  state?: string
  running_job_count?: number | null
  experiment_id?: string | null
  experiment_name?: string | null
  created_by_id?: number | string | null
  created_by?: UserIdentitySnapshot | null
  created_at?: string | null
  submitted_at?: string | null
  started_at?: string | null
  finished_at?: string | null
}

const props = defineProps<{
  kind: 'experiments' | 'jobs'
  items: ProjectActivityItem[]
  readState: 'available' | 'forbidden' | 'error'
  loading: boolean
  time: (value: string | null | undefined) => string
  experimentReadable?: boolean
  jobReadable?: boolean
  canDeleteExperiment?: boolean
  deletingId?: string
  total: number | null
  page: number
  pageSize: number
  sortBy: string
  descending: boolean
}>()
const emit = defineEmits<{ details: [id: string]; delete: [id: string]; locateExperiment: [experimentId: string]; retry: []; change: [value: { page: number; pageSize: number; sortBy: string; descending: boolean }] }>()
const { t } = useTrainingI18n(), { xs } = useDisplay()
const ready = computed(() => !props.loading && props.readState === 'available' && props.total !== null)
const hasRunningColumn = computed(() => props.kind === 'experiments' && props.jobReadable === true
  && props.items.some(item => typeof item.running_job_count === 'number'))
const headers = computed(() => [
  { title: t(`training_core.projectDetail.${props.kind}.headers.name`), key: 'name' },
  ...(props.kind === 'experiments' ? [
    ...(hasRunningColumn.value ? [{ title: t('training_core.projectDetail.experiments.headers.running', '运行状态'), key: 'running_job_count', sortable: false }] : []),
    { title: t('training_core.projectDetail.experiments.headers.description'), key: 'description' },
    { title: t('training_core.projectDetail.experiments.headers.createdBy'), key: 'created_by_id' },
  ] : [
    ...(props.experimentReadable ? [{ title: t('training_core.projectDetail.jobs.headers.experiment'), key: 'experiment', sortable: false }] : []),
    { title: t('training_core.projectDetail.jobs.headers.state'), key: 'state' },
  ]),
  { title: t(`training_core.projectDetail.${props.kind}.headers.createdAt`), key: props.kind === 'jobs' ? 'submitted_at' : 'created_at' },
  ...(props.kind === 'jobs' ? [{ title: t('training_core.projectDetail.jobs.headers.updatedAt'), key: 'updated_at', sortable: false }] : []),
  { title: t('training_core.projectDetail.common.actions'), key: 'actions', sortable: false, width: (props.kind === 'jobs' && props.experimentReadable) || (props.kind === 'experiments' && props.canDeleteExperiment) ? 104 : 64 },
])
const notice = computed(() => t(`training_core.projectDetail.overview.${props.kind === 'experiments' ? 'latestExperiment' : 'latestJob'}.${props.readState === 'forbidden' ? 'noPermission' : 'loadFailed'}`))
const detailLabel = computed(() => t(`training_core.projectDetail.overview.${props.kind === 'experiments' ? 'latestExperiment' : 'latestJob'}.open`))
const deleteExperimentLabel = computed(() => t('training_core.experimentDetail.actions.deleteExperiment', '删除实验'))
const locateExperimentLabel = computed(() => t('training_core.projectDetail.jobs.actions.locateExperiment', '定位实验'))
function name(item: ProjectActivityItem): string {
  return item.name?.trim() || item.entrypoint?.trim() || t(props.kind === 'jobs' ? 'training_core.projectDetail.jobs.fallbackName' : 'training_core.common.empty')
}
function runningJobCount(item: ProjectActivityItem): number {
  return typeof item.running_job_count === 'number' && item.running_job_count > 0 ? item.running_job_count : 0
}
function runningLabel(item: ProjectActivityItem): string {
  return t('training_core.projectDetail.experiments.runningCount', '运行中 {count}', { count: runningJobCount(item) })
}
function experimentName(item: ProjectActivityItem): string {
  return item.experiment_name?.trim() || t('training_core.common.empty')
}
function canLocateExperiment(item: ProjectActivityItem): boolean {
  return ready.value && props.experimentReadable === true
    && Boolean(item.experiment_id) && Boolean(item.experiment_name?.trim())
}
function canDeleteExperimentRow(item: ProjectActivityItem): boolean {
  return ready.value && props.kind === 'experiments' && props.canDeleteExperiment === true
    && props.items.some(candidate => candidate.id === item.id)
}
function deleteExperiment(item: ProjectActivityItem): void {
  if (canDeleteExperimentRow(item) && !props.deletingId) emit('delete', item.id)
}
function createdAt(item: ProjectActivityItem): string { return props.time(props.kind === 'jobs' ? item.submitted_at : item.created_at) }
function updatedAt(item: ProjectActivityItem): string { return props.time(item.finished_at || item.started_at || item.submitted_at) }
function open(id: string): void { if (ready.value && props.items.some(item => item.id === id)) emit('details', id) }
function locateExperiment(item: ProjectActivityItem): void {
  if (canLocateExperiment(item) && item.experiment_id) emit('locateExperiment', item.experiment_id)
}
function onRowClick(_event: Event, row: { item: ProjectActivityItem }): void { open(row.item.id) }
function onOptions(value: { page: number; itemsPerPage: number; sortBy: Array<{ key: string; order: 'asc' | 'desc' }> }): void {
  if (!ready.value) return
  const sortBy = value.sortBy[0]?.key || '', descending = value.sortBy[0]?.order === 'desc'
  if (value.page !== props.page || value.itemsPerPage !== props.pageSize || sortBy !== props.sortBy || descending !== props.descending) {
    emit('change', { page: value.page, pageSize: value.itemsPerPage, sortBy, descending })
  }
}
</script>

<template>
  <div v-if="loading" class="pa-3">
    <v-skeleton-loader type="table" :aria-label="t('training_core.common.loading')" />
  </div>
  <div v-else-if="readState !== 'available' || total === null" class="pa-4">
    <v-alert :type="readState === 'forbidden' ? 'info' : 'error'" variant="tonal" density="compact">
      {{ notice }}
      <template v-if="readState !== 'forbidden'" #append>
        <v-btn variant="text" size="small" @click="emit('retry')">{{ t('training_core.common.actions.retry') }}</v-btn>
      </template>
    </v-alert>
  </div>
  <div v-else-if="items.length === 0" class="project-activity-table__empty sm-list-table--page">
    <v-icon :icon="kind === 'experiments' ? 'mdi-flask-outline' : 'mdi-play-circle-outline'" size="36" />
    <p>{{ t(`training_core.projectDetail.${kind}.empty`) }}</p>
    <slot name="empty-action" />
  </div>
  <v-data-table-server v-else class="project-activity-table sm-list-table sm-list-table--pinned-actions sm-list-table--page" fixed-header :items="items" :items-length="total" :page="page" :items-per-page="pageSize" :items-per-page-options="[5,10,25,50,100,200]" :sort-by="sortBy ? [{ key: sortBy, order: descending ? 'desc' : 'asc' }] : []" :headers="headers" density="compact" item-value="id" :mobile="false" @click:row="onRowClick" @update:options="onOptions">
    <template v-if="xs" #item="{ item }">
      <tr class="project-activity-table__mobile-row"><td :colspan="headers.length">
        <article class="project-activity-table__item">
          <header class="project-activity-table__heading">
            <button type="button" class="project-activity-table__name" :title="name(item)" @click="open(item.id)">{{ name(item) }}</button>
            <JobStateBadge v-if="kind === 'jobs'" :state="item.state || ''" />
            <div class="sm-row-actions">
              <v-btn v-if="kind === 'jobs' && canLocateExperiment(item)" icon="mdi-crosshairs-gps" color="default" variant="text" size="small" rounded="lg" :title="locateExperimentLabel" :aria-label="locateExperimentLabel" @click.stop="locateExperiment(item)" />
              <v-btn v-if="kind === 'experiments' && canDeleteExperimentRow(item)" icon="mdi-delete-outline" color="error" variant="text" size="small" rounded="lg" :loading="deletingId === item.id" :disabled="Boolean(deletingId)" :title="deleteExperimentLabel" :aria-label="deleteExperimentLabel" @click.stop="deleteExperiment(item)" />
              <v-btn icon="mdi-information-outline" color="default" variant="text" size="small" rounded="lg" :title="detailLabel" :aria-label="detailLabel" @click.stop="open(item.id)" />
            </div>
          </header>
          <p v-if="kind === 'experiments'" class="project-activity-table__description" :title="item.description || undefined">{{ item.description || t('training_core.common.empty') }}</p>
          <div v-if="kind === 'experiments'" class="project-activity-table__byline">
            <v-chip v-if="jobReadable && runningJobCount(item) > 0" size="x-small" color="success" variant="tonal">{{ runningLabel(item) }}</v-chip>
            <UserIdentity :user="item.created_by" :user-id="item.created_by_id" :show-secondary="false" :size="20" />
            <time class="project-activity-table__time">{{ createdAt(item) }}</time>
          </div>
          <dl v-else class="project-activity-table__times">
            <div v-if="experimentReadable"><dt>{{ t('training_core.projectDetail.jobs.headers.experiment') }}</dt><dd>{{ experimentName(item) }}</dd></div>
            <div><dt>{{ t('training_core.projectDetail.jobs.headers.createdAt') }}</dt><dd class="project-activity-table__time">{{ createdAt(item) }}</dd></div>
            <div><dt>{{ t('training_core.projectDetail.jobs.headers.updatedAt') }}</dt><dd class="project-activity-table__time">{{ updatedAt(item) }}</dd></div>
          </dl>
        </article>
      </td></tr>
    </template>
    <template #[`item.name`]="{ item }">
      <button class="project-activity-table__name" :class="{ 'project-activity-table__name--mono': kind === 'jobs' }" type="button" :title="name(item)" @click.stop="open(item.id)">{{ name(item) }}</button>
    </template>
    <template #[`item.running_job_count`]="{ item }">
      <v-chip v-if="runningJobCount(item) > 0" size="small" color="success" variant="tonal" :title="runningLabel(item)" :aria-label="runningLabel(item)">{{ runningLabel(item) }}</v-chip>
      <span v-else class="project-activity-table__muted">{{ t('training_core.common.empty') }}</span>
    </template>
    <template #[`item.description`]="{ item }"><span class="project-activity-table__description" :title="item.description || undefined">{{ item.description || t('training_core.common.empty') }}</span></template>
    <template #[`item.created_by_id`]="{ item }"><UserIdentity :user="item.created_by" :user-id="item.created_by_id" :show-secondary="false" /></template>
    <template #[`item.experiment`]="{ item }"><span class="project-activity-table__experiment" :title="experimentName(item)">{{ experimentName(item) }}</span></template>
    <template #[`item.state`]="{ item }"><JobStateBadge :state="item.state || ''" /></template>
    <template #[`item.created_at`]="{ item }"><time class="project-activity-table__time">{{ createdAt(item) }}</time></template>
    <template #[`item.submitted_at`]="{ item }"><time class="project-activity-table__time">{{ createdAt(item) }}</time></template>
    <template #[`item.updated_at`]="{ item }"><time class="project-activity-table__time">{{ updatedAt(item) }}</time></template>
    <template #[`item.actions`]="{ item }"><div class="sm-row-actions" @click.stop><v-btn v-if="kind === 'jobs' && canLocateExperiment(item)" icon="mdi-crosshairs-gps" color="default" size="small" variant="text" rounded="lg" :title="locateExperimentLabel" :aria-label="locateExperimentLabel" @click="locateExperiment(item)" /><v-btn v-if="kind === 'experiments' && canDeleteExperimentRow(item)" icon="mdi-delete-outline" color="error" size="small" variant="text" rounded="lg" :loading="deletingId === item.id" :disabled="Boolean(deletingId)" :title="deleteExperimentLabel" :aria-label="deleteExperimentLabel" @click="deleteExperiment(item)" /><v-btn icon="mdi-information-outline" color="default" size="small" variant="text" rounded="lg" :title="detailLabel" :aria-label="detailLabel" @click="open(item.id)" /></div></template>
  </v-data-table-server>
</template>

<style scoped>
.project-activity-table :deep(thead th) {
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}
.project-activity-table :deep(tbody tr) {
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}
.project-activity-table :deep(tbody tr:hover) {
  background: rgba(var(--v-theme-primary), 0.045);
}
.project-activity-table :deep(td) {
  height: 44px;
}
.project-activity-table__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 44px 16px;
  text-align: center;
  color: rgba(var(--v-theme-on-surface), 0.62);
}
.project-activity-table__empty p { margin: 4px 0 0; font-size: 13.5px; }
.project-activity-table__name {
  display: block;
  min-width: 0;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-primary));
  font-size: 13.5px;
  font-weight: 600;
  text-align: start;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.project-activity-table__name:hover { text-decoration: underline; text-underline-offset: 2px; }
.project-activity-table__name--mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
}
.project-activity-table__description {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  margin: 0;
  overflow: hidden;
  overflow-wrap: anywhere;
  color: rgba(var(--v-theme-on-surface), 0.64);
  font-size: 13px;
}
.project-activity-table__time {
  color: rgba(var(--v-theme-on-surface), 0.66);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.project-activity-table__muted {
  color: rgba(var(--v-theme-on-surface), 0.48);
  font-size: 13px;
}
.project-activity-table__experiment {
  display: block;
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.project-activity-table__item { display: grid; gap: 4px; padding: 8px 0; }
.project-activity-table__item > :deep(.v-chip) { justify-self: start; max-width: 100%; }
.project-activity-table__heading { display: flex; gap: 8px; align-items: center; }
.project-activity-table__heading > .project-activity-table__name { flex: 1; }
.project-activity-table__byline { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; font-size: 0.75rem; }
.project-activity-table__times dt { color: rgba(var(--v-theme-on-surface), 0.56); }
.project-activity-table__times { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; font-size: 0.75rem; }
.project-activity-table__times dd { margin: 3px 0 0; overflow-wrap: anywhere; }
@media (max-width: 599px) {
  .project-activity-table :deep(thead) { display: none; }
  .project-activity-table :deep(table) { width: 100%; table-layout: fixed; }
  .project-activity-table .project-activity-table__mobile-row > td { height: auto; padding: 0 12px; white-space: normal; }
  .project-activity-table__heading > .project-activity-table__name { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; white-space: normal; overflow-wrap: anywhere; }
  .project-activity-table__times { margin: 0; }
}
</style>
