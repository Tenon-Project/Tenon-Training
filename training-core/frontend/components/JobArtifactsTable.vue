<template>
  <JobResultTable :label="t('training_core.jobDetail.tabs.artifacts')" class="training-job-detail__results-table--artifacts">
    <colgroup><col class="artifact-name"><col class="artifact-type"><col class="artifact-size"><col class="artifact-hash"><col class="artifact-source"><col class="artifact-actions"></colgroup>
    <thead><tr>
      <th>{{ t('training_core.jobDetail.artifacts.headers.name') }}</th>
      <th>{{ t('training_core.jobDetail.artifacts.headers.type') }}</th>
      <th>{{ t('training_core.jobDetail.artifacts.headers.size') }}</th>
      <th>{{ t('training_core.jobDetail.artifacts.headers.hash') }}</th>
      <th>{{ t('training_core.jobDetail.artifacts.headers.source') }}</th>
      <th class="text-end">{{ t('training_core.jobDetail.artifacts.headers.actions') }}</th>
    </tr></thead>
    <tbody><tr v-for="item in items" :key="item.id">
      <td class="artifact-name-cell">
        <div>{{ item.name || objectName(item.object_key) }}</div>
        <v-chip
          v-if="item.object_status === 'verified'"
          size="x-small"
          variant="tonal"
          color="success"
          class="mt-1"
          data-test="artifact-object-verified"
        >{{ t('training_core.jobDetail.artifacts.objectVerified', '对象已验证') }}</v-chip>
        <v-chip
          v-else-if="item.object_status === 'missing'"
          size="x-small"
          variant="tonal"
          color="error"
          class="mt-1"
          data-test="artifact-object-missing"
        >{{ t('training_core.jobDetail.artifacts.objectMissing', '对象缺失') }}</v-chip>
      </td>
      <td><v-chip size="small" variant="tonal" color="primary">{{ artifactTypeLabel(item.artifact_type) }}</v-chip></td>
      <td class="job-result-table__mono">{{ formatBytes(item.size_bytes) }}</td>
      <td>
        <span v-if="item.sha256" class="artifact-hash-cell">
          <code class="job-result-table__code" :title="item.sha256">{{ item.sha256.slice(0, 12) }}...</code>
          <v-btn
            :icon="copiedId === item.id ? 'mdi-check' : 'mdi-content-copy'"
            size="x-small"
            variant="text"
            :color="copiedId === item.id ? 'success' : 'default'"
            rounded="lg"
            :disabled="busy"
            :title="copiedId === item.id ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制')"
            :aria-label="copiedId === item.id ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制')"
            @click="copyHash(item)"
          />
        </span>
        <span v-else class="job-result-table__muted">{{ t('training_core.common.empty') }}</span>
      </td>
      <td>{{ artifactSourceLabel(item.source) }}</td>
      <td><div class="job-result-table__actions">
        <v-btn icon="mdi-download" size="small" variant="text" color="default" rounded="lg" :loading="downloadingId === item.id" :disabled="busy || item.object_status === 'missing'" :title="item.object_status === 'missing' ? t('training_core.jobDetail.artifacts.objectMissing', '对象缺失') : t('training_core.jobDetail.actions.download')" :aria-label="t('training_core.jobDetail.actions.download')" @click="emit('download', item.id)" />
        <v-btn v-if="canDelete" icon="mdi-delete-outline" size="small" variant="text" color="error" rounded="lg" :loading="deletingId === item.id" :disabled="busy" :title="t('training_core.jobDetail.actions.delete')" :aria-label="t('training_core.jobDetail.actions.delete')" @click="emit('delete', item.id)" />
      </div></td>
    </tr></tbody>
  </JobResultTable>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import JobResultTable from './JobResultTable.vue'
import { useJobResultPresentation } from '../composables/useJobResultPresentation.ts'
import type { JobArtifactItem } from '../types/jobResults.ts'
defineProps<{ items: readonly JobArtifactItem[]; canDelete: boolean; busy: boolean; downloadingId: string; deletingId: string }>()
const emit = defineEmits<{ download: [id: string]; delete: [id: string] }>()
const { t, objectName, formatBytes, artifactTypeLabel, artifactSourceLabel } = useJobResultPresentation()

const copiedId = ref('')
let copyTimer: number | null = null

async function copyHash(item: JobArtifactItem): Promise<void> {
  if (!item.sha256) return
  try {
    await navigator.clipboard?.writeText(item.sha256)
    copiedId.value = item.id
    if (copyTimer !== null) window.clearTimeout(copyTimer)
    copyTimer = window.setTimeout(() => { copiedId.value = '' }, 1600)
  } catch {
    copiedId.value = ''
  }
}

onBeforeUnmount(() => {
  if (copyTimer !== null) window.clearTimeout(copyTimer)
})
</script>

<style scoped>
.artifact-name { width: 29%; }
.artifact-type { width: 15%; }
.artifact-size { width: 10%; }
.artifact-hash { width: 18%; }
.artifact-source { width: 12%; }
.artifact-actions { width: 16%; }
.artifact-name-cell { font-weight: 500; }
.artifact-hash-cell {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
</style>
