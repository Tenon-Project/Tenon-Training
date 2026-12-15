<template>
  <JobResultTable :label="t('training_core.jobDetail.tabs.checkpoints')" class="training-job-detail__results-table--checkpoints">
    <colgroup><col class="checkpoint-step"><col class="checkpoint-metric"><col class="checkpoint-policy"><col class="checkpoint-object"><col class="checkpoint-actions"></colgroup>
    <thead><tr>
      <th>{{ t('training_core.jobDetail.checkpoints.headers.step') }}</th>
      <th>{{ t('training_core.jobDetail.checkpoints.headers.metric') }}</th>
      <th>{{ t('training_core.jobDetail.checkpoints.headers.policy') }}</th>
      <th>{{ t('training_core.jobDetail.checkpoints.headers.object') }}</th>
      <th class="text-end">{{ t('training_core.jobDetail.checkpoints.headers.mark') }}</th>
    </tr></thead>
    <tbody><tr v-for="item in items" :key="item.id">
      <td class="job-result-table__mono checkpoint-step-cell">{{ item.step }}</td>
      <td class="job-result-table__mono">{{ item.metric_name || t('training_core.common.empty') }} <span v-if="item.metric_value !== null && item.metric_value !== undefined && item.metric_value !== ''">= {{ item.metric_value }}</span></td>
      <td>{{ retentionPolicyLabel(item.retention_policy) }}</td>
      <td class="job-result-table__mono" :title="checkpointObjectTitle(item.artifact)">
        <div>{{ checkpointObjectLabel(item.artifact) }}</div>
        <div v-if="checkpointObjectHash(item.artifact)" class="text-caption text-medium-emphasis">{{ checkpointObjectHash(item.artifact) }}</div>
      </td>
      <td>
        <div class="checkpoint-cell__trailing">
          <div v-if="item.is_latest || item.is_best" class="checkpoint-markers">
            <v-chip v-if="item.is_latest" size="x-small" variant="tonal" color="primary">{{ t('training_core.jobDetail.checkpoints.latest') }}</v-chip>
            <v-chip v-if="item.is_best" size="x-small" variant="tonal" color="success">{{ t('training_core.jobDetail.checkpoints.best') }}</v-chip>
          </div>
          <div class="job-result-table__actions">
            <v-btn v-if="item.artifact?.id" icon="mdi-download" size="small" variant="text" color="default" rounded="lg" :loading="downloadingId === item.artifact.id" :disabled="busy" :title="t('training_core.jobDetail.actions.download')" :aria-label="t('training_core.jobDetail.actions.download')" @click="emit('download', item.artifact.id)" />
            <v-btn v-if="canWrite" icon="mdi-clock-check-outline" size="small" variant="text" color="default" rounded="lg" :loading="markingId === item.id" :disabled="busy" :title="t('training_core.jobDetail.actions.markLatest')" :aria-label="t('training_core.jobDetail.actions.markLatest')" @click="emit('mark', item.id, 'latest')" />
            <v-btn v-if="canWrite" icon="mdi-star-outline" size="small" variant="text" color="success" rounded="lg" :loading="markingId === item.id" :disabled="busy" :title="t('training_core.jobDetail.actions.markBest')" :aria-label="t('training_core.jobDetail.actions.markBest')" @click="emit('mark', item.id, 'best')" />
          </div>
        </div>
      </td>
    </tr></tbody>
  </JobResultTable>
</template>

<script setup lang="ts">
import JobResultTable from './JobResultTable.vue'
import { useJobResultPresentation } from '../composables/useJobResultPresentation.ts'
import type { JobCheckpointItem } from '../types/jobResults.ts'
defineProps<{ items: readonly JobCheckpointItem[]; canWrite: boolean; busy: boolean; downloadingId: string; markingId: string }>()
const emit = defineEmits<{ download: [id: string]; mark: [id: string, kind: 'latest' | 'best'] }>()
const { t, checkpointObjectLabel, checkpointObjectHash, checkpointObjectTitle, retentionPolicyLabel } = useJobResultPresentation()
</script>

<style scoped>
.checkpoint-step { width: 12%; }
.checkpoint-metric { width: 24%; }
.checkpoint-policy { width: 13%; }
.checkpoint-object { width: 25%; }
.checkpoint-actions { width: 26%; }
.checkpoint-step-cell { font-weight: 600; }
.checkpoint-cell__trailing {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
}
.checkpoint-markers {
  display: inline-flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
}
</style>
