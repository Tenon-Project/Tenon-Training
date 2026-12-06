<template>
  <v-select
    :model-value="modelValue"
    :items="branches"
    item-title="name"
    item-value="id"
    :label="props.label || t('training_core.datasetBranchSelector.label', '分支')"
    density="compact"
    variant="outlined"
    hide-details="auto"
    :no-data-text="t('training_core.datasetBranchSelector.empty', '暂无分支（默认直接提交）')"
    :persistent-placeholder="branches.length === 0 && !loading"
    :required="props.required"
    :loading="loading"
    class="dataset-branch-selector"
    @update:model-value="emit('update:modelValue', String($event || ''))"
  >
    <template v-if="branches.length === 0 && !loading && !modelValue" #prepend-inner>
      <span class="dataset-branch-selector__default">
        {{ t('training_core.datasetBranchSelector.defaultHead', '默认主线') }}
      </span>
    </template>
  </v-select>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{
  modelValue: string
  projectId: string
  datasetId: string
  label?: string
  required?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
  (e: 'branches-loaded', value: DatasetBranchItem[]): void
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

interface DatasetBranchItem {
  id: string
  name: string
  head_version_id?: string | null
  is_locked?: boolean
}

interface ListResponse<TItem> {
  list?: TItem[]
}

const branches = ref<DatasetBranchItem[]>([])
const loading = ref(false)

/** 直接读取后端分支事实源，避免从版本列表推断分支投影。 */
async function loadBranches(): Promise<void> {
  if (!props.projectId || !props.datasetId) {
    branches.value = []
    emit('branches-loaded', branches.value)
    return
  }
  loading.value = true
  try {
    const resp = await apiCall<ListResponse<DatasetBranchItem>>(
      c => c.get<ListResponse<DatasetBranchItem>>(trainingEndpoints.datasets.branches(props.datasetId)),
      { silent: true },
    )
    branches.value = Array.isArray(resp?.list) ? resp.list : []
  } catch {
    branches.value = []
  } finally {
    loading.value = false
    emit('branches-loaded', branches.value)
  }
}

watch(() => props.projectId, () => {
  void loadBranches()
})

watch(() => props.datasetId, () => {
  void loadBranches()
}, { immediate: true })
</script>

<style scoped>
.dataset-branch-selector :deep(.v-field) {
  align-items: center;
}

.dataset-branch-selector :deep(.v-field__prepend-inner) {
  padding-top: 0;
  align-items: center;
}

.dataset-branch-selector__default {
  font-size: 13px;
  line-height: 1.3;
  color: rgba(var(--v-theme-on-surface), 0.72);
  white-space: nowrap;
}
</style>
