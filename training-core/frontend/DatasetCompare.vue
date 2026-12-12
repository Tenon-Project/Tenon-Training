<template>
  <v-container fluid class="dataset-compare pa-0">
    <div class="d-flex align-center ga-3 mb-4">
      <v-btn icon="mdi-arrow-left" variant="text" @click="goBack()" />
      <div>
        <h2 class="text-h6 mb-0">{{ t('training_core.datasetCompare.title', '版本对比') }}</h2>
        <div class="text-caption text-medium-emphasis">{{ datasetName }}</div>
      </div>
    </div>
    <v-alert v-if="loadState === 'loading'" type="info" variant="tonal" class="mb-4">
      {{ t('training_core.datasetCompare.loading', '正在读取数据集…') }}
    </v-alert>
    <v-alert v-else-if="loadState === 'error'" type="error" variant="tonal" class="mb-4">
      <div class="d-flex align-center ga-3 flex-wrap">
        <span>{{ loadErrorText }}</span>
        <v-btn size="small" variant="text" @click="reload">{{ t('training_core.common.actions.retry', '重试') }}</v-btn>
      </div>
    </v-alert>
    <DatasetVersionDiff
      v-if="effectiveProjectId"
      :project-id="effectiveProjectId"
      :dataset-id="datasetId"
      :initial-version-id="String(route.query.versionId || '')"
    />
  </v-container>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi, trainingApiErrorStatus } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import DatasetVersionDiff from './components/DatasetVersionDiff.vue'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

const route = useRoute()
const router = useRouter()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

interface DatasetDetailItem {
  id: string
  name?: string
  project_id?: string | number | null
}

const datasetProjectId = ref('')
const datasetName = ref('')
const loadState = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const loadErrorText = ref('')
const datasetId = computed(() => trainingRouteParam(route, 'datasetId'))
const effectiveProjectId = computed(() => String(route.query.projectId || datasetProjectId.value || ''))
const { goBack } = useTrainingPageBack({
  fallback: () => datasetId.value
    ? {
        path: `/plugins/training-core/datasets/${datasetId.value}`,
        query: effectiveProjectId.value ? { projectId: effectiveProjectId.value } : undefined,
      }
    : '/plugins/training-core/projects',
})

/** 加载数据集归属项目，确保无 projectId query 时仍能从后端事实源解析。 */
async function loadDatasetProject(): Promise<void> {
  loadState.value = 'loading'
  loadErrorText.value = t('training_core.datasetCompare.loadFailed', '数据集读取失败。')
  try {
    const dataset = await apiCall<DatasetDetailItem>(
      c => c.get(trainingEndpoints.datasets.detail(datasetId.value)),
      { silent: true },
    )
    datasetProjectId.value = dataset?.project_id == null ? '' : String(dataset.project_id)
    datasetName.value = dataset?.name || ''
    if (effectiveProjectId.value) {
      await apiCall(
        c => c.get(trainingEndpoints.projects.datasetVersions(effectiveProjectId.value, datasetId.value)),
        { silent: true },
      )
    }
    loadState.value = 'ready'
  } catch (err: unknown) {
    loadState.value = 'error'
    if (trainingApiErrorStatus(err) === 403) {
      loadErrorText.value = t('training_core.datasetCompare.loadFailedForbidden', '无权访问该数据集。')
    }
  }
}

function reload(): void {
  void loadDatasetProject()
}

onMounted(loadDatasetProject)
</script>
