<template>
  <v-dialog :model-value="modelValue" max-width="720" @update:model-value="handleDialogModelUpdate">
    <v-card>
      <v-card-title class="d-flex align-center">
        <v-icon class="me-2" icon="mdi-source-merge" />
        {{ t('training_core.datasetMerge.title', '合并数据集分支') }}
      </v-card-title>
      <v-card-text>
        <DatasetBranchSelector
          v-model="sourceBranchId"
          :project-id="projectId"
          :dataset-id="datasetId"
          :label="t('training_core.datasetMerge.fields.sourceBranch', '来源分支')"
          required
          class="mt-2"
        />
        <DatasetBranchSelector
          v-model="targetBranchId"
          :project-id="projectId"
          :dataset-id="datasetId"
          :label="t('training_core.datasetMerge.fields.targetBranch', '目标分支')"
          required
          class="mt-3"
        />
        <v-text-field
          v-model="version"
          :label="t('training_core.datasetMerge.fields.version', '新版本号')"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          required
          class="mt-3"
        />
        <v-checkbox
          v-model="allowConflicts"
          :label="t('training_core.datasetMerge.fields.allowConflicts', '允许冲突时以来源分支覆盖目标分支')"
          density="compact"
          hide-details
        />
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" :disabled="merging" @click="close">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
        <v-btn color="primary" variant="tonal" :loading="merging" :disabled="merging" @click="merge">{{ t('training_core.datasetMerge.actions.merge', '合并') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import DatasetBranchSelector from './DatasetBranchSelector.vue'

const props = defineProps<{
  modelValue: boolean
  datasetId: string
  projectId: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
  (e: 'merged'): void
}>()

const { apiCall, showSuccess, showError } = useTrainingApi()
const { t } = useTrainingI18n()

interface MergeBranchPayload {
  source_branch_id: string
  target_branch_id: string
  version: string
  allow_conflicts: boolean
}

interface MergeBranchResponse {
  merged_version_id?: string
  files_added?: number
  files_removed?: number
  files_modified?: number
}

const sourceBranchId = ref('')
const targetBranchId = ref('')
const version = ref('merge')
const allowConflicts = ref(false)
const merging = ref(false)

/** 对话框打开时重置表单，关闭时不保留上次分支选择。 */
watch(() => props.modelValue, (open: boolean) => {
  if (!open) return
  sourceBranchId.value = ''
  targetBranchId.value = ''
  version.value = 'merge'
  allowConflicts.value = false
})

/** 同步 v-dialog 状态；合并提交中禁止关闭。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && merging.value) return
  emit('update:modelValue', Boolean(value))
}

/** 关闭合并弹窗。 */
function close(): void {
  if (merging.value) return
  emit('update:modelValue', false)
}

/** 构造后端合并 payload 并执行真实合并 API。 */
async function merge(): Promise<void> {
  const source = sourceBranchId.value.trim()
  const target = targetBranchId.value.trim()
  const nextVersion = version.value.trim()
  if (!source || !target) {
    showError(t('training_core.datasetMerge.validation.branchRequired', '请选择来源分支和目标分支'))
    return
  }
  if (source === target) {
    showError(t('training_core.datasetMerge.validation.branchDifferent', '来源分支和目标分支不能相同'))
    return
  }
  if (!nextVersion) {
    showError(t('training_core.datasetMerge.validation.versionRequired', '新版本号必填'))
    return
  }
  const payload: MergeBranchPayload = {
    source_branch_id: source,
    target_branch_id: target,
    version: nextVersion,
    allow_conflicts: allowConflicts.value,
  }
  merging.value = true
  try {
    await apiCall<MergeBranchResponse>(
      c => c.post<MergeBranchResponse>(trainingEndpoints.datasets.mergeBranch(props.datasetId), payload),
    )
  } finally {
    merging.value = false
  }
  showSuccess(t('training_core.datasetMerge.messages.merged', '数据集分支已合并'))
  emit('merged')
  emit('update:modelValue', false)
}
</script>
