<script setup lang="ts">
import { computed } from 'vue'
import type { CvatImportRunSummary } from '../cvatImportTypes.ts'
import { cvatDateTimeLabel, cvatImportStatusMeta, cvatSourceLabel, cvatTemplateLabel } from '../composables/cvatImportPresentation.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'
import type { CvatImportSort } from '../composables/useCvatImportNavigation.ts'
const props = defineProps<{ items: CvatImportRunSummary[]; busy: boolean; page: number; pageSize: number; sortBy: CvatImportSort[] }>()
const emit = defineEmits<{ open: [run: CvatImportRunSummary]; 'update:page': [page: number]; 'update:pageSize': [size: number]; 'update:sortBy': [sort: CvatImportSort[]] }>()
const { t } = useCvatI18n()
function sortValue(run: CvatImportRunSummary, key: string): string | number {
  switch (key) {
    case 'dataset_name': return run.dataset_name
    case 'source_name_snapshot': return run.source_name_snapshot
    case 'template_id': return run.template_id
    case 'status': return run.status
    case 'progress': return run.progress
    case 'created_at': return run.created_at || ''
    default: return ''
  }
}
const mobileItems = computed(() => {
  const sorted = [...props.items]
  const sort = props.sortBy[0]
  if (sort) sorted.sort((left, right) => {
    const a = sortValue(left, sort.key)
    const b = sortValue(right, sort.key)
    const comparison = typeof a === 'number' && typeof b === 'number' ? a - b : String(a).localeCompare(String(b))
    return sort.order === 'desc' ? -comparison : comparison
  })
  if (props.pageSize === -1) return sorted
  return sorted.slice((props.page - 1) * props.pageSize, props.page * props.pageSize)
})
const pageCount = computed(() => props.pageSize === -1 ? 1 : Math.max(1, Math.ceil(props.items.length / props.pageSize)))
const headers = computed(() => [
  { title: t('training_cvat.runs.headers.dataset', '数据集'), key: 'dataset_name' },
  { title: t('training_cvat.runs.headers.source', 'CVAT 来源'), key: 'source_name_snapshot' },
  { title: t('training_cvat.runs.headers.template', '训练模板'), key: 'template_id' },
  { title: t('training_cvat.runs.headers.status', '状态'), key: 'status' },
  { title: t('training_cvat.runs.headers.progress', '进度'), key: 'progress' },
  { title: t('training_cvat.runs.headers.createdAt', '创建时间'), key: 'created_at' },
  { title: '', key: 'actions', sortable: false, align: 'end' as const },
])
function actionLabel(run: CvatImportRunSummary) {
  if (run.status === 'failed') return t('training_cvat.runs.actions.handleFailure', '查看原因并处理')
  if (run.status === 'completed') return t('training_cvat.runs.actions.viewResult', '查看结果')
  return t('training_cvat.runs.actions.viewProgress', '查看进度')
}

</script>

<template>
      <v-card variant="outlined">
      <v-data-table class="cvat-runs__table sm-list-table--page" :headers="headers" :items="items" :loading="busy" item-value="id"
        :page="page" :items-per-page="pageSize" :sort-by="sortBy"
        @update:page="emit('update:page', $event)" @update:items-per-page="emit('update:pageSize', $event)" @update:sort-by="emit('update:sortBy', $event)"
        :no-data-text="t('training_cvat.runs.filters.noMatch', '没有匹配的导入记录')">
        <template #[`item.dataset_name`]="{ item }">
          <div class="py-3">
            <div class="font-weight-medium cvat-runs__dataset-name" :title="item.dataset_name">{{ item.dataset_name }}</div>
            <div class="text-caption text-medium-emphasis">{{ t('training_cvat.runs.version', '版本 {version}', { version: item.requested_version || t('training_cvat.common.notAvailable', '—') }) }}</div>
          </div>
        </template>
        <template #[`item.source_name_snapshot`]="{ item }">
          <span class="text-body-2">{{ cvatSourceLabel(item.source_kind, item.source_name_snapshot, t) }}</span>
        </template>
        <template #[`item.template_id`]="{ item }">
          <span class="text-body-2">{{ cvatTemplateLabel(item.template_id, t) }}</span>
        </template>
        <template #[`item.status`]="{ item }">
          <v-chip
            :color="cvatImportStatusMeta(item.status, t).color"
            :prepend-icon="cvatImportStatusMeta(item.status, t).icon"
            size="small"
            variant="tonal"
          >
            {{ cvatImportStatusMeta(item.status, t).label }}
          </v-chip>
        </template>
        <template #[`item.progress`]="{ item }">
          <div class="cvat-progress-cell">
            <v-progress-linear
              :model-value="item.progress"
              :color="cvatImportStatusMeta(item.status, t).color"
              height="8"
              rounded
            />
            <span class="text-caption">{{ item.progress }}%</span>
          </div>
        </template>
        <template #[`item.created_at`]="{ item }">
          <span class="text-body-2 text-no-wrap">{{ cvatDateTimeLabel(item.created_at, t) }}</span>
        </template>
        <template #[`item.actions`]="{ item }">
          <v-btn
            variant="text"
            size="small"
            append-icon="mdi-chevron-right"
            :color="item.status === 'failed' ? 'error' : 'primary'"
            @click="emit('open', item)"
          >
            {{ actionLabel(item) }}
          </v-btn>
        </template>
      </v-data-table>

      <div class="cvat-runs__mobile-list">
        <v-alert v-if="!items.length" type="info" variant="tonal">{{ t('training_cvat.runs.filters.noMatch', '没有匹配的导入记录') }}</v-alert>
        <v-progress-linear v-if="busy" indeterminate color="primary" class="mb-3" />
        <v-card v-for="run in mobileItems" :key="`mobile-${run.id}`" class="cvat-runs__mobile-card" variant="outlined">
          <v-card-text>
            <div class="d-flex align-start justify-space-between ga-3">
              <div class="cvat-runs__mobile-title text-subtitle-1 font-weight-medium" :title="run.dataset_name">{{ run.dataset_name }}</div>
              <v-chip
                class="cvat-runs__mobile-state"
                :color="cvatImportStatusMeta(run.status, t).color"
                :prepend-icon="cvatImportStatusMeta(run.status, t).icon"
                size="small"
                variant="tonal"
              >
                {{ cvatImportStatusMeta(run.status, t).label }}
              </v-chip>
            </div>
            <div class="text-caption text-medium-emphasis mt-1">
              {{ t('training_cvat.runs.version', '版本 {version}', { version: run.requested_version || t('training_cvat.common.notAvailable', '—') }) }}
            </div>
            <dl class="cvat-runs__mobile-meta mt-4">
              <div>
                <dt>{{ t('training_cvat.runs.headers.source', 'CVAT 来源') }}</dt>
                <dd>{{ cvatSourceLabel(run.source_kind, run.source_name_snapshot, t) }}</dd>
              </div>
              <div>
                <dt>{{ t('training_cvat.runs.headers.template', '训练模板') }}</dt>
                <dd>{{ cvatTemplateLabel(run.template_id, t) }}</dd>
              </div>
              <div class="cvat-runs__mobile-wide">
                <dt>{{ t('training_cvat.runs.headers.progress', '进度') }}</dt>
                <dd>
                  <div class="cvat-progress-cell">
                    <v-progress-linear
                      :model-value="run.progress"
                      :color="cvatImportStatusMeta(run.status, t).color"
                      height="8"
                      rounded
                    />
                    <span class="text-caption">{{ run.progress }}%</span>
                  </div>
                </dd>
              </div>
              <div class="cvat-runs__mobile-wide">
                <dt>{{ t('training_cvat.runs.headers.createdAt', '创建时间') }}</dt>
                <dd>{{ cvatDateTimeLabel(run.created_at, t) }}</dd>
              </div>
            </dl>
            <div class="cvat-runs__mobile-actions mt-4">
              <v-btn
                variant="tonal"
                size="small"
                append-icon="mdi-chevron-right"
                :color="run.status === 'failed' ? 'error' : 'primary'"
                @click="emit('open', run)"
              >
                {{ actionLabel(run) }}
              </v-btn>
            </div>
          </v-card-text>
        </v-card>
        <v-pagination v-if="pageCount > 1" :model-value="page" :length="pageCount" :total-visible="5"
          density="comfortable" @update:model-value="emit('update:page', $event)" />
      </div>
    </v-card>
</template>

<style scoped>
.cvat-progress-cell { display: grid; grid-template-columns: minmax(100px, 1fr) auto; align-items: center; gap: 10px; min-width: 160px; }
.cvat-runs__dataset-name { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; max-width: 260px; overflow: hidden; overflow-wrap: anywhere; }
.cvat-runs__mobile-list { display: none; }
.cvat-runs__mobile-title, .cvat-runs__mobile-meta dd { min-width: 0; overflow-wrap: anywhere; }
.cvat-runs__mobile-title { flex: 1; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; }
.cvat-runs__mobile-state { flex-shrink: 0; }
.cvat-runs__mobile-card { background: rgb(var(--v-theme-surface)); }
.cvat-runs__mobile-meta { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 16px; margin-bottom: 0; }
.cvat-runs__mobile-meta dt { color: rgb(var(--v-theme-on-surface-variant)); font-size: .75rem; margin-bottom: 2px; }
.cvat-runs__mobile-meta dd { margin: 0; }
.cvat-runs__mobile-wide { grid-column: 1 / -1; }
.cvat-runs__mobile-actions { display: flex; flex-wrap: wrap; gap: 8px; }
@media (max-width: 599px) {
  .cvat-runs__table { display: none; }
  .cvat-runs__mobile-list { display: grid; gap: 12px; padding: 12px; }
}
:deep(.v-card--variant-outlined), :deep(.v-card--variant-tonal) { background: rgb(var(--v-theme-surface)); }
</style>
