<template>
  <JobResultTable :label="t('training_core.jobDetail.tabs.checkpoints')" class="training-job-detail__results-table--checkpoints">
    <colgroup><col class="checkpoint-step"><col class="checkpoint-metric"><col class="checkpoint-policy"><col class="checkpoint-object"><col class="checkpoint-mark"><col class="checkpoint-actions"></colgroup>
    <thead><tr>
      <th scope="col">{{ t('training_core.jobDetail.checkpoints.headers.step') }}</th>
      <th scope="col">{{ t('training_core.jobDetail.checkpoints.headers.metric') }}</th>
      <th scope="col">{{ t('training_core.jobDetail.checkpoints.headers.policy') }}</th>
      <th scope="col">{{ t('training_core.jobDetail.checkpoints.headers.file', '文件') }}</th>
      <th scope="col">{{ t('training_core.jobDetail.checkpoints.headers.mark') }}</th>
      <th scope="col" class="text-end">{{ t('training_core.jobDetail.artifacts.headers.actions') }}</th>
    </tr></thead>
    <tbody><tr v-for="item in items" :key="item.id">
      <td class="job-result-table__mono checkpoint-step-cell" :data-label="t('training_core.jobDetail.checkpoints.headers.step')">
        <span :title="checkpointStepTitle(item)">{{ checkpointStepLabel(item) }}</span>
        <v-icon v-if="item.step_source === 'filename'" icon="mdi-information-outline" size="14" class="ms-1 text-medium-emphasis" :title="checkpointStepTitle(item)" :aria-label="checkpointStepTitle(item)" />
      </td>
      <td class="job-result-table__mono" :data-label="t('training_core.jobDetail.checkpoints.headers.metric')"><span class="checkpoint-metric-value" :title="item.metric_name ? [item.metric_name, item.metric_value].filter(v => v !== null && v !== undefined && v !== '').join(' = ') : ''">{{ item.metric_name || t('training_core.common.empty') }}<template v-if="item.metric_value !== null && item.metric_value !== undefined && item.metric_value !== ''"> = {{ item.metric_value }}</template></span></td>
      <td :data-label="t('training_core.jobDetail.checkpoints.headers.policy')">{{ retentionPolicyLabel(item.retention_policy) }}</td>
      <td class="checkpoint-file-cell" :data-label="t('training_core.jobDetail.checkpoints.headers.file', '文件')">
        <div class="checkpoint-filename" :title="checkpointObjectTitle(item.artifact)">{{ checkpointObjectLabel(item.artifact) }}</div>
        <details v-if="checkpointPath(item.artifact)" class="checkpoint-path">
          <summary :title="checkpointPath(item.artifact)">{{ checkpointObjectHash(item.artifact) || t('training_core.jobDetail.checkpoints.fileDetails', '路径详情') }}</summary>
          <div class="checkpoint-path__detail">{{ checkpointPath(item.artifact) }}</div>
          <v-btn v-if="clipboardAvailable" :icon="copiedId === item.id ? 'mdi-check' : 'mdi-content-copy'" size="x-small" variant="text" :disabled="busy" :title="t('training_core.jobDetail.checkpoints.copyPath', '复制路径')" :aria-label="t('training_core.jobDetail.checkpoints.copyPath', '复制路径')" @click="copyPath(item)" />
        </details>
      </td>
      <td :data-label="t('training_core.jobDetail.checkpoints.headers.mark')">
          <div v-if="item.is_latest || item.is_best" class="checkpoint-markers">
            <v-chip v-if="item.is_latest" size="x-small" variant="tonal" color="primary">{{ t('training_core.jobDetail.checkpoints.latest') }}</v-chip>
            <v-chip v-if="item.is_best" size="x-small" variant="tonal" color="success">{{ t('training_core.jobDetail.checkpoints.best') }}</v-chip>
          </div>
          <span v-else class="job-result-table__muted">{{ t('training_core.common.empty', '—') }}</span>
      </td>
      <td :data-label="t('training_core.jobDetail.artifacts.headers.actions')">
          <div class="job-result-table__actions">
            <v-btn v-if="item.artifact?.id" icon="mdi-download" size="small" variant="text" color="default" rounded="lg" :loading="downloadingId === item.artifact.id" :disabled="busy" :title="t('training_core.jobDetail.actions.download')" :aria-label="t('training_core.jobDetail.actions.download')" @click="emit('download', item.artifact.id)" />
            <v-btn v-if="canWrite" icon="mdi-clock-check-outline" size="small" variant="text" color="default" rounded="lg" :loading="markingId === item.id" :disabled="busy" :title="t('training_core.jobDetail.actions.markLatest')" :aria-label="t('training_core.jobDetail.actions.markLatest')" @click="emit('mark', item.id, 'latest')" />
            <v-btn v-if="canWrite" icon="mdi-star-outline" size="small" variant="text" color="success" rounded="lg" :loading="markingId === item.id" :disabled="busy" :title="t('training_core.jobDetail.actions.markBest')" :aria-label="t('training_core.jobDetail.actions.markBest')" @click="emit('mark', item.id, 'best')" />
          </div>
      </td>
    </tr></tbody>
  </JobResultTable>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import JobResultTable from './JobResultTable.vue'
import { useJobResultPresentation } from '../composables/useJobResultPresentation.ts'
import type { JobCheckpointItem } from '../types/jobResults.ts'
defineProps<{ items: readonly JobCheckpointItem[]; canWrite: boolean; busy: boolean; downloadingId: string; markingId: string }>()
const emit = defineEmits<{ download: [id: string]; mark: [id: string, kind: 'latest' | 'best'] }>()
const { t, checkpointObjectLabel, checkpointObjectHash, checkpointObjectTitle, checkpointPath, checkpointStepLabel, checkpointStepTitle, retentionPolicyLabel } = useJobResultPresentation()
const copiedId = ref('')
const clipboardAvailable = typeof navigator !== 'undefined' && typeof navigator.clipboard?.writeText === 'function'
let copyTimer: ReturnType<typeof setTimeout> | undefined
async function copyPath(item: JobCheckpointItem) {
  try {
    await navigator.clipboard.writeText(checkpointPath(item.artifact))
    copiedId.value = item.id
    if (copyTimer !== undefined) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copiedId.value = '' }, 1500)
  } catch { copiedId.value = '' }
}
onBeforeUnmount(() => { if (copyTimer !== undefined) clearTimeout(copyTimer) })
</script>

<style scoped>
.training-job-detail__results-table--checkpoints { container: checkpoints / inline-size; }
.checkpoint-step { width: 6rem; }
.checkpoint-metric { width: 10rem; }
.checkpoint-policy { width: 7rem; }
.checkpoint-object { width: auto; }
.checkpoint-mark { width: 7.5rem; }
.checkpoint-actions { width: 9rem; }
.checkpoint-step-cell { font-weight: 600; white-space: nowrap; }
.checkpoint-metric-value { display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.training-job-detail__results-table--checkpoints :deep(thead th:last-child) { background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface))) !important; }
.checkpoint-file-cell { min-width: 0; }
.checkpoint-filename { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.checkpoint-path { font-size: .75rem; color: rgba(var(--v-theme-on-surface), .62); }
.checkpoint-path summary { cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-family: monospace; }
.checkpoint-path__detail { margin-block: .3rem; overflow-wrap: anywhere; user-select: text; font-family: monospace; }
.checkpoint-markers {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
}
@container checkpoints (max-width: 48rem) {
  .training-job-detail__results-table--checkpoints :deep(table) { min-width: 0; display: block; }
  .training-job-detail__results-table--checkpoints :deep(thead),
  .training-job-detail__results-table--checkpoints :deep(colgroup) { display: none; }
  tbody { display: block; }
  .training-job-detail__results-table--checkpoints :deep(tbody > tr) { display: grid; height: auto !important; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .1rem; padding: .5rem; border-bottom: 1px solid rgba(var(--v-border-color), .16); }
  .training-job-detail__results-table--checkpoints :deep(tbody > tr > td) { display: block; height: auto !important; min-height: 0; min-width: 0; position: static !important; padding: .4rem .6rem !important; border-bottom: 0 !important; }
  tbody td::before { content: attr(data-label); display: block; font: 500 .75rem/1.5 sans-serif; color: rgba(var(--v-theme-on-surface), .62); }
  .checkpoint-file-cell { order: -1; grid-column: 1 / -1; }
  tbody td:last-child { grid-column: 1 / -1; }
  .training-job-detail__results-table--checkpoints :deep(.job-result-table__actions) { justify-content: flex-start; }
}
</style>
