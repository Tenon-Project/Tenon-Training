<script setup lang="ts">
import { computed } from 'vue'
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import type { CvatImportRunSummary } from '../cvatImportTypes.ts'
import { cvatImportStatusMeta } from '../composables/cvatImportPresentation.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'
import CvatImportRunFacts from './CvatImportRunFacts.vue'

const props = withDefaults(defineProps<{
  run: CvatImportRunSummary
  projectId: string
  showClose?: boolean
  compactMobile?: boolean
}>(), { showClose: true, compactMobile: false })

const emit = defineEmits<{ close: [] }>()
const { t } = useCvatI18n()
const statusMeta = () => cvatImportStatusMeta(props.run.status, t)
const detailUrl = computed(() =>
  `/plugins/training-cvat/projects/${encodeURIComponent(props.projectId)}/imports/${encodeURIComponent(props.run.id)}`,
)
</script>

<template>
  <article class="cvat-run-summary-panel sm-detail-panel">
    <header class="cvat-run-summary-panel__header sm-detail-panel__header">
      <PluginSheetHandle v-if="compactMobile" :label="t('training_cvat.sheet.close', '向下拖动或点击关闭')" @close="emit('close')" />
      <div class="min-width-0">
        <PluginExpandableTitle class="mb-2" :title="props.run.dataset_name" :reset-key="props.run.id" :collapsible="compactMobile" :expand-label="t('training_cvat.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_cvat.sheet.collapseTitle', '收起标题')" />
        <v-chip :color="statusMeta().color" :prepend-icon="statusMeta().icon" size="small" variant="tonal">
          {{ statusMeta().label }} · {{ props.run.progress }}%
        </v-chip>
      </div>
      <div v-if="props.showClose" class="sm-detail-panel__tools"><v-btn icon="mdi-close" variant="text" size="small" :aria-label="t('training_cvat.runs.detail.close', '关闭详情')" :title="t('training_cvat.runs.detail.close', '关闭详情')" @click="emit('close')" /></div>
    </header>
    <div class="sm-detail-panel__body">
    <v-progress-linear class="my-4" :model-value="props.run.progress" :color="statusMeta().color" height="8" rounded :aria-label="t('training_cvat.runs.detail.progressAria', '导入进度 {progress}%', { progress: props.run.progress })" />
    <p class="text-body-2 text-medium-emphasis mb-4">{{ statusMeta().description }}</p>

    <CvatImportRunFacts :run="props.run" compact />

    <v-alert v-if="props.run.status === 'failed' && props.run.error_summary" type="error" variant="tonal" class="mt-4" density="comfortable">
      {{ props.run.error_summary }}
    </v-alert>

    <v-alert v-if="props.run.status === 'completed'" type="success" variant="tonal" class="mt-4" density="comfortable">
      {{ t('training_cvat.runs.detail.completed', '已创建数据集版本，可进入详情查看结果。') }}
    </v-alert>

    <div class="cvat-run-summary-panel__actions mt-5">
      <v-btn block color="primary" variant="tonal" append-icon="mdi-arrow-right" :to="detailUrl">
        {{ t('training_cvat.runs.detail.openDetail', '打开导入详情') }}
      </v-btn>
    </div>
    </div>
  </article>
</template>

<style scoped>
.cvat-run-summary-panel {
  min-width: 0;
  background: rgb(var(--v-theme-surface));
}

.cvat-run-summary-panel__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.cvat-run-summary-panel__header > div {
  min-width: 0;
}

.cvat-run-summary-panel :deep(.v-btn__content) {
  text-transform: none;
}
</style>
