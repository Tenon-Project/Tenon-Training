<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { ArtifactOutputResult } from '../types/artifactDelivery.ts'

const props = defineProps<{
  outputs: ArtifactOutputResult[]
  canRetry: boolean
  busy: boolean
}>()
const emit = defineEmits<{ retry: [] }>()
const { t } = useTrainingI18n()

/** 返回声明产物状态的芯片颜色。 */
function statusColor(status: string): string {
  if (status === 'ready') return 'success'
  if (status === 'pending' || status === 'uploading') return 'primary'
  if (status === 'failed') return 'error'
  if (status === 'missing' || status === 'skipped') return 'warning'
  return 'grey'
}
</script>

<template>
  <v-card variant="outlined" class="training-job-detail__surface-card mb-4">
    <v-card-title class="training-job-detail__card-heading training-job-detail__card-heading--compact">
      <span class="training-job-detail__card-heading-title">
        <v-icon icon="mdi-export-variant" size="18" class="training-job-detail__card-heading-icon" />
        <span>{{ t('training_core.jobDetail.artifacts.declaredOutputs', '声明产物输出') }}</span>
      </span>
      <div class="d-flex align-center ga-2">
        <v-btn
          v-if="props.canRetry"
          size="small"
          variant="text"
          color="primary"
          :loading="props.busy"
          @click="emit('retry')"
        >
          {{ t('training_core.jobDetail.artifacts.retryCollection', '重新收集') }}
        </v-btn>
        <v-chip size="x-small" variant="tonal" color="grey">{{ props.outputs.length }}</v-chip>
      </div>
    </v-card-title>
    <v-divider />
    <v-list density="compact" class="training-job-detail__output-list py-0">
      <v-list-item v-for="output in props.outputs" :key="output.name" class="training-job-detail__output-item">
        <template #title>
          <span class="font-weight-medium">{{ output.name }}</span>
        </template>
        <template #subtitle>
          <code class="training-job-detail__path-code">{{ output.path }}</code>
          <span v-if="output.mode && output.mode !== 'file'" class="ms-2">{{ t(`training_core.artifactDelivery.modes.${output.mode}`) }}</span>
          <code v-if="output.pattern" class="training-job-detail__path-code ms-2">{{ output.pattern }}</code>
          <span v-if="output.member_count" class="ms-2">{{ t('training_core.artifactDelivery.archiveMembers', { count: output.member_count }) }}</span>
          <div v-for="match in output.matches || []" :key="match.path" class="text-caption mt-1">
            <code>{{ match.path }}</code> · {{ t(`training_core.artifactDelivery.status.${match.status}`) }}
          </div>
          <div v-if="output.detail" class="text-caption text-error mt-1">{{ output.detail }}</div>
        </template>
        <template #append>
          <v-chip size="small" variant="tonal" :color="statusColor(output.status)">
            {{ t(`training_core.artifactDelivery.status.${output.status}`) }}
          </v-chip>
        </template>
      </v-list-item>
    </v-list>
  </v-card>
</template>
