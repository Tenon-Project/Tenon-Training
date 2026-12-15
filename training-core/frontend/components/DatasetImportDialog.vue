<template>
  <v-dialog v-model="visible" max-width="620" persistent>
    <v-card>
      <v-card-title class="d-flex align-center ga-2">
        <v-icon color="primary">mdi-cloud-download-outline</v-icon>
        {{ t('training_core.datasetList.import.title', '从外部导入数据集') }}
      </v-card-title>
      <v-card-text>
        <v-form ref="formRef" @submit.prevent>
          <v-btn-toggle v-model="draft.provider" mandatory divided variant="outlined" density="comfortable" class="mb-4">
            <v-btn value="hf">
              <ProviderLogo provider="hf" :size="18" class="mr-2" />
              {{ t('training_core.datasetList.import.providers.hf', 'HuggingFace') }}
            </v-btn>
            <v-btn value="modelscope">
              <ProviderLogo provider="modelscope" :size="18" class="mr-2" />
              {{ t('training_core.datasetList.import.providers.modelscope', 'ModelScope') }}
            </v-btn>
          </v-btn-toggle>

          <v-text-field
            v-model="draft.repo_id"
            :label="t('training_core.datasetList.import.fields.repoId', '远端仓库')"
            :placeholder="repoPlaceholder"
            :hint="repoHint"
            :rules="[repoRule]"
            persistent-hint
            variant="outlined"
            density="comfortable"
          />

          <v-autocomplete
            v-model="draft.branch"
            :items="revisionOptions"
            :loading="loadingRevisions"
            :label="t('training_core.datasetList.import.fields.branch', '分支 / 标签')"
            :hint="branchHint"
            persistent-hint
            variant="outlined"
            density="comfortable"
            clearable
            hide-no-data
            class="mt-4"
            @update:model-value="onBranchChange"
            @update:focused="onBranchFocus"
          >
            <!-- selection slot：单选组合框只有它（或 chips）才允许把自由输入的文本
                 在失焦时提交为 model 值，否则手输分支会在失焦时被清空 -->
            <template #selection="{ item }">
              <span>{{ item?.title }}</span>
            </template>
          </v-autocomplete>

          <v-autocomplete
            v-model="draft.commit"
            :items="commitOptions"
            :loading="loadingCommits"
            :label="t('training_core.datasetList.import.fields.commit', '提交（可选）')"
            :hint="commitHint"
            persistent-hint
            variant="outlined"
            density="comfortable"
            clearable
            hide-no-data
            :menu-props="{ maxHeight: 320 }"
            class="mt-4"
            @update:focused="onCommitFocus"
          >
            <!-- 同分支字段：允许手输完整 SHA（selection slot 使自由文本失焦时提交） -->
            <template #selection="{ item }">
              <span>{{ item?.title }}</span>
            </template>
          </v-autocomplete>

          <v-text-field
            v-model="draft.datasetName"
            :label="t('training_core.datasetList.import.fields.datasetName', '平台数据集名称')"
            :hint="t('training_core.datasetList.import.hints.datasetName', '留空使用远端仓库名')"
            persistent-hint
            variant="outlined"
            density="comfortable"
            class="mt-4"
          />
          <v-text-field
            v-model="draft.versionLabel"
            name="version_label"
            :label="t('training_core.datasetList.import.fields.versionLabel', '版本号（可选）')"
            maxlength="100"
            variant="outlined"
            density="comfortable"
            class="mt-4"
          />
        </v-form>

        <v-alert v-if="errorMessage" type="error" variant="tonal" density="compact" class="mt-4">{{ errorMessage }}</v-alert>

        <div v-if="running" class="import-progress">
          <v-progress-linear indeterminate color="primary" height="4" rounded />
          <p>{{ t('training_core.datasetList.import.running', '正在导入，请保持页面打开…') }}</p>
        </div>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" :disabled="running" @click="close">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
        <v-btn color="primary" variant="flat" :loading="running" @click="submit">
          {{ t('training_core.datasetList.import.submit', '开始导入') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'

import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import ProviderLogo from './ProviderLogo.vue'

/** 外部数据集来源。 */
type ImportProvider = 'hf' | 'modelscope'

/** 导入结果。 */
interface ImportResult {
  job_id?: string
  dataset_id?: string
  version_id?: string
  state?: string
  total_files?: number
}

const props = defineProps<{
  modelValue: boolean
  projectId: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'imported', result: ImportResult): void
}>()

const { t } = useTrainingI18n()
const { apiCall } = useTrainingApi()
const formRef = ref<{ validate: () => Promise<{ valid: boolean }> } | null>(null)
const running = ref(false)
const errorMessage = ref('')
const loadingRevisions = ref(false)
const loadingCommits = ref(false)
const revisionOptions = ref<Array<{ title: string; value: string }>>([])
const commitOptions = ref<Array<{ title: string; value: string }>>([])
const draft = ref<{
  provider: ImportProvider
  repo_id: string
  branch: string
  commit: string
  datasetName: string
  versionLabel: string
}>({
  provider: 'hf',
  repo_id: '',
  branch: '',
  commit: '',
  datasetName: '',
  versionLabel: '',
})

const branchHint = computed(() => (
  revisionOptions.value.length
    ? t('training_core.datasetList.import.hints.branchPick', '选择分支或标签；留空使用默认分支')
    : t('training_core.datasetList.import.hints.branch', '留空使用远端默认分支，也可手填')
))

const commitHint = computed(() => (
  commitOptions.value.length
    ? t('training_core.datasetList.import.hints.commitPick', '选择具体提交可固定内容；留空取分支最新')
    : t('training_core.datasetList.import.hints.commit', '留空取分支最新；也可手填完整 SHA')
))

async function loadRevisions(): Promise<void> {
  const repoId = draft.value.repo_id.trim()
  if (!repoId) {
    revisionOptions.value = []
    return
  }
  loadingRevisions.value = true
  try {
    const response = await apiCall<{ list?: Array<{ name: string; commit: string; kind: string }> }>(
      client => client.get(trainingEndpoints.datasets.datasetImportRevisions(props.projectId), {
        params: { provider: draft.value.provider, repo_id: repoId },
      }),
      { silent: true },
    )
    const rows = Array.isArray(response?.list) ? response.list : []
    revisionOptions.value = rows.map(row => ({
      title: row.kind === 'tag' ? `${row.name} (tag)` : row.name,
      value: row.name,
    }))
  } catch {
    // 上游不提供分支列表时不应阻塞导入：保持手填输入。
    revisionOptions.value = []
  } finally {
    loadingRevisions.value = false
  }
}

async function loadCommits(): Promise<void> {
  const repoId = draft.value.repo_id.trim()
  if (!repoId) {
    commitOptions.value = []
    return
  }
  loadingCommits.value = true
  try {
    const response = await apiCall<{ list?: Array<{ commit: string; title: string }> }>(
      client => client.get(trainingEndpoints.datasets.datasetImportCommits(props.projectId), {
        params: {
          provider: draft.value.provider,
          repo_id: repoId,
          // 空串由后端按 provider 默认分支归一，前端不预设分支名
          revision: draft.value.branch.trim() || '',
        },
      }),
      { silent: true },
    )
    const rows = Array.isArray(response?.list) ? response.list : []
    commitOptions.value = rows.map(row => ({
      title: row.title ? `${row.commit.slice(0, 10)} · ${row.title}` : row.commit.slice(0, 10),
      value: row.commit,
    }))
  } catch {
    commitOptions.value = []
  } finally {
    loadingCommits.value = false
  }
}

function onBranchChange(): void {
  // 换分支后旧的提交不再属于当前分支，必须清空重取。
  draft.value.commit = ''
  commitOptions.value = []
  if (draft.value.branch) void loadCommits()
}

function onCommitFocus(focused: boolean): void {
  if (focused && !commitOptions.value.length) void loadCommits()
}

function onBranchFocus(focused: boolean): void {
  if (focused && !revisionOptions.value.length) void loadRevisions()
}

const visible = computed({
  get: () => props.modelValue,
  set: value => emit('update:modelValue', value),
})

const repoPlaceholder = computed(() => (
  draft.value.provider === 'hf'
    ? t('training_core.datasetList.import.placeholders.hf', '例如 squad 或 stanfordnlp/imdb')
    : t('training_core.datasetList.import.placeholders.modelscope', '例如 modelscope/clue')
))

const repoHint = computed(() => (
  draft.value.provider === 'hf'
    ? t('training_core.datasetList.import.hints.hf', 'HuggingFace 数据集 ID；单段写法表示官方组织下的数据集')
    : t('training_core.datasetList.import.hints.modelscope', 'ModelScope 数据集 ID，格式为 组织/名称')
))

/** 校验远端仓库标识。 */
function repoRule(value: unknown): true | string {
  const text = String(value ?? '').trim()
  if (!text) {
    return t('training_core.datasetList.import.validation.repoRequired', '请填写远端仓库')
  }
  return /^[\w.-]+(\/[\w.-]+)?$/.test(text)
    ? true
    : t('training_core.datasetList.import.validation.repoInvalid', '仓库标识只能包含字母、数字、点、横线和下划线')
}

/** 由仓库标识推导默认数据集名。 */
function deriveName(repoId: string): string {
  const parts = repoId.split('/').filter(Boolean)
  return parts.length ? parts[parts.length - 1] : repoId
}

/** 关闭对话框。 */
function close(): void {
  visible.value = false
  errorMessage.value = ''
}

/** 提交导入。 */
async function submit(): Promise<void> {
  const result = await formRef.value?.validate()
  if (result && !result.valid) return
  if (!props.projectId) {
    errorMessage.value = t('training_core.datasetList.import.validation.projectMissing', '缺少项目上下文，无法导入')
    return
  }
  running.value = true
  errorMessage.value = ''
  const repoId = draft.value.repo_id.trim()
  try {
    const response = await apiCall<ImportResult>(
      client => client.post<ImportResult>(
        trainingEndpoints.datasets.createDatasetImport(props.projectId),
        {
          provider: draft.value.provider,
          repo_id: repoId,
          // 选了具体提交就按提交导入，否则跟随分支最新；两者都留空时发空串，
          // 由后端按 provider 默认分支归一（HF=main、ModelScope=master），
          // 前端不得替 provider 预设分支名。
          revision: draft.value.commit.trim() || draft.value.branch.trim() || '',
          dataset_name: draft.value.datasetName.trim() || deriveName(repoId),
          version_label: draft.value.versionLabel.trim(),
        },
      ),
      { silent: true },
    )
    if (response === null) throw new Error(t('training_core.datasetList.import.errors.failed', '导入失败'))
    emit('imported', response ?? {})
    visible.value = false
    draft.value = { provider: 'hf', repo_id: '', branch: '', commit: '', datasetName: '', versionLabel: '' }
    revisionOptions.value = []
    commitOptions.value = []
  } catch (error) {
    // 复用插件统一错误提取：优先响应体业务 message（如「数据集或修订不存在」），
    // 屏蔽「Request failed with status code 404」这类裸传输层文案。
    errorMessage.value = trainingApiErrorMessage(
      error, t('training_core.datasetList.import.errors.failed', '导入失败'),
    )
  } finally {
    running.value = false
  }
}
</script>

<style scoped>
.import-progress { display: flex; flex-direction: column; gap: 6px; margin-top: 12px; }
.import-progress p { margin: 0; font-size: 12px; color: rgba(var(--v-theme-on-surface), 0.6); }
</style>
