<template>
  <v-dialog v-model="visible" :max-width="dialogMaxWidth" persistent>
    <v-card>
      <v-card-title class="d-flex align-center ga-2">
        <v-icon color="primary">mdi-cloud-download-outline</v-icon>
        {{ editSeed?.target ? t('training_core.datasetDetail.importSource.update', '更新数据集') : editSeed ? t('training_core.datasetList.importJobs.modifyTitle', '修改导入参数') : t('training_core.datasetList.import.title', '从外部导入数据集') }}
      </v-card-title>
      <v-card-text>
        <div v-if="editSeed?.target?.branchName" class="text-body-2 text-medium-emphasis mb-3">{{ t('training_core.datasetDetail.importSource.targetBranch', '目标分支') }} · {{ editSeed.target.branchName }}</div>
        <v-alert v-if="editSeed?.target?.bootstrapMain" type="info" variant="tonal" density="compact" class="mb-3">{{ t('training_core.datasetDetail.importSource.bootstrapMain', '当前数据集没有分支。更新成功时，将以当前版本为起点创建 main 分支；失败或无变化时不创建分支。') }}</v-alert>
        <v-btn-toggle v-if="!editSeed" v-model="draft.provider" mandatory divided variant="outlined" density="comfortable" class="mb-4">
          <v-btn value="hf">
            <ProviderLogo provider="hf" :size="18" class="mr-2" />
            {{ t('training_core.datasetList.import.providers.hf', 'HuggingFace') }}
          </v-btn>
          <v-btn value="modelscope">
            <ProviderLogo provider="modelscope" :size="18" class="mr-2" />
            {{ t('training_core.datasetList.import.providers.modelscope', 'ModelScope') }}
          </v-btn>
          <v-btn v-for="source in externalSources" :key="source.provider" :value="source.provider">
            <v-icon v-if="source.icon" :icon="source.icon" size="18" class="mr-2" />
            {{ source.label }}
          </v-btn>
        </v-btn-toggle>

        <template v-if="editSeed && !activeExternalSource && !['hf', 'modelscope'].includes(draft.provider)">
          <v-progress-linear v-if="externalLoading" indeterminate />
          <v-alert v-else type="error" variant="tonal">{{ t('training_core.datasetList.import.errors.failed', '导入来源加载失败') }}</v-alert>
        </template>
        <template v-else-if="activeExternalSource">
          <component
            v-if="activeExternalSource.component"
            :is="activeExternalSource.component"
            :project-id="projectId"
            :initial-import="editSeed || undefined"
            :key="editSeed?.runId || draft.provider"
            embedded
            @submitted="onExternalSubmitted"
          />
        </template>

        <v-form v-else ref="formRef" @submit.prevent>
          <v-text-field
            v-model="draft.repo_id"
            :readonly="Boolean(editSeed?.target)"
            :label="t('training_core.datasetList.import.fields.repoId', '远端仓库')"
            :placeholder="repoPlaceholder"
            :hint="repoHint"
            :rules="[repoRule]"
            persistent-hint
            variant="outlined"
            density="comfortable"
          />

          <v-alert v-if="editSeed?.target && !editSeed.replaceRun && /^[a-f0-9]{40,64}$/i.test(String(editSeed.parameters.revision || ''))" type="info" variant="tonal" density="compact" class="mt-3">{{ t('training_core.datasetDetail.importSource.pinnedUpdate', '原导入固定于某个提交。本次默认读取远端最新版本，也可以选择分支或提交。') }}</v-alert>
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
            :readonly="Boolean(editSeed?.target)"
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
        <v-btn v-if="!activeExternalSource && ['hf', 'modelscope'].includes(draft.provider)" color="primary" variant="flat" :loading="running" @click="submit">
          {{ t('training_core.datasetList.import.submit', '开始导入') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, inject, ref, shallowRef, watch, type Component } from 'vue'

import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { readComponentMeta, type PluginPageComponentMeta, type PluginComponentLoaderHost, type DatasetImportEditSeed } from '../utils/importComponents.ts'
import ProviderLogo from './ProviderLogo.vue'

/** 外部数据集来源：内置 hf/modelscope，加插件动态贡献的来源。 */
type ImportProvider = 'hf' | 'modelscope' | (string & {})

/** 导入结果。 */
interface ImportResult {
  id?: string
  job?: { id?: string }
  job_id?: string
  dataset_id?: string
  version_id?: string
  state?: string
  total_files?: number
  provider?: ImportProvider
  run_id?: string
}

/** 由插件贡献的外部导入来源（组件声明 props.external_import_provider）。 */
interface ExternalImportSource {
  provider: string
  label: string
  icon: string
  component: Component
}

interface ExternalSubmittedRun {
  id: string
  dataset_name?: string
  requested_version?: string
  status?: string
}

const props = defineProps<{
  modelValue: boolean
  projectId: string
  editSeed?: DatasetImportEditSeed | null
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'imported', result: ImportResult): void
}>()

const { t } = useTrainingI18n()
const { apiCall } = useTrainingApi()
const pluginHost = inject<PluginComponentLoaderHost | null>('pluginFrontendHost', null)
const formRef = ref<{ validate: () => Promise<{ valid: boolean }> } | null>(null)
const running = ref(false)
const errorMessage = ref('')
const loadingRevisions = ref(false)
const loadingCommits = ref(false)
const revisionOptions = ref<Array<{ title: string; value: string }>>([])
const commitOptions = ref<Array<{ title: string; value: string }>>([])
const externalSources = shallowRef<ExternalImportSource[]>([])
let externalProbe: Promise<void> | null = null
const externalLoading = ref(false)
let wasEditing = false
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
const activeExternalSource = computed(
  () => externalSources.value.find(source => source.provider === draft.value.provider) || null,
)
const dialogMaxWidth = computed(() => (activeExternalSource.value ? 960 : 620))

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
  const project = props.projectId
  const provider = draft.value.provider
  loadingRevisions.value = true
  try {
    const response = await apiCall<{ list?: Array<{ name: string; commit: string; kind: string }> }>(
      client => client.get(trainingEndpoints.datasets.datasetImportRevisions(props.projectId), {
        params: { provider: draft.value.provider, repo_id: repoId },
      }),
      { silent: true },
    )
    if (project !== props.projectId || provider !== draft.value.provider || repoId !== draft.value.repo_id.trim()) return
    const rows = Array.isArray(response?.list) ? response.list : []
    revisionOptions.value = rows.map(row => ({
      title: row.kind === 'tag' ? `${row.name} (tag)` : row.name,
      value: row.name,
    }))
    if (draft.value.branch && !revisionOptions.value.some(row => row.value === draft.value.branch)) revisionOptions.value.push({ title: draft.value.branch, value: draft.value.branch })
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
  const project = props.projectId
  const provider = draft.value.provider
  const branch = draft.value.branch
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
    if (project !== props.projectId || provider !== draft.value.provider || repoId !== draft.value.repo_id.trim() || branch !== draft.value.branch) return
    const rows = Array.isArray(response?.list) ? response.list : []
    commitOptions.value = rows.map(row => ({
      title: row.title ? `${row.commit.slice(0, 10)} · ${row.title}` : row.commit.slice(0, 10),
      value: row.commit,
    }))
    if (draft.value.commit && !commitOptions.value.some(row => row.value === draft.value.commit)) commitOptions.value.push({ title: draft.value.commit, value: draft.value.commit })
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

/** 读取组件声明的 external_import_provider 元数据（宿主只发布通用约定，不点名具体插件）。 */
function readExternalSourceMeta(meta: PluginPageComponentMeta): {
  provider: string
  label: string
  icon: string
} | null {
  const props = meta.props
  if (!props || typeof props !== 'object' || Array.isArray(props)) return null
  const record = props as Record<string, unknown>
  const provider = typeof record.external_import_provider === 'string' ? record.external_import_provider.trim() : ''
  if (!provider) return null
  const fallbackLabel = typeof record.external_import_label === 'string' && record.external_import_label.trim()
    ? record.external_import_label.trim()
    : provider
  const label = t(`training_core.datasetList.import.providers.${provider}`, fallbackLabel)
  const icon = typeof record.external_import_icon === 'string' ? record.external_import_icon.trim() : ''
  return { provider, label, icon }
}

/** 探测已启用且当前用户有权限的插件外部导入来源，并装载对应组件。 */
async function loadExternalSources(): Promise<void> {
  const listComponents = pluginHost?.listComponents
  const loadComponent = pluginHost?.loadComponent
  if (!listComponents || !loadComponent) {
    externalSources.value = []
    return
  }
  if (externalSources.value.length) return
  if (externalProbe) return externalProbe
  externalLoading.value = true
  externalProbe = (async () => {
    try {
      const components = await listComponents('page')
      if (!Array.isArray(components)) throw new Error('plugin components unavailable')
      const loadedSources: ExternalImportSource[] = []
      const seen = new Set(['hf', 'modelscope'])
      for (const raw of components) {
        const meta = readComponentMeta(raw)
        if (!meta) continue
        const sourceMeta = readExternalSourceMeta(meta)
        if (!sourceMeta || seen.has(sourceMeta.provider)) continue
        try {
          const loaded = await loadComponent(meta.plugin_id!, meta.entry_file!, meta)
          if (!loaded) continue
          loadedSources.push({ ...sourceMeta, component: loaded })
          seen.add(sourceMeta.provider)
        } catch {
          // 单个来源加载失败不影响其他来源与内置来源。
        }
      }
      externalSources.value = loadedSources
    } catch {
      externalSources.value = []
    } finally {
      externalProbe = null
      externalLoading.value = false
    }
  })()
  return externalProbe
}

/** 外部来源导入创建完成后回传宿主：刷新数据集列表并关闭弹窗。 */
function onExternalSubmitted(run: ExternalSubmittedRun): void {
  emit('imported', {
    provider: activeExternalSource.value?.provider || draft.value.provider,
    run_id: run.id,
    state: run.status || 'queued',
    dataset_id: '',
    total_files: 0,
  })
  visible.value = false
  errorMessage.value = ''
}

watch(visible, (open) => {
  if (open) {
    if (props.editSeed) {
      const seed = props.editSeed.parameters
      const revision = String(seed.revision || '')
      const pinned = /^[a-f0-9]{40,64}$/i.test(revision)
      draft.value = { provider: props.editSeed.provider, repo_id: String(seed.repo_id || ''), branch: pinned ? '' : revision,
        commit: pinned && (!props.editSeed.target || props.editSeed.replaceRun) ? revision : '', datasetName: String(seed.dataset_name || ''), versionLabel: String(seed.version_label || '') }
      revisionOptions.value = draft.value.branch ? [{ title: draft.value.branch, value: draft.value.branch }] : []
      commitOptions.value = draft.value.commit ? [{ title: draft.value.commit, value: draft.value.commit }] : []
      wasEditing = true
      if (['hf', 'modelscope'].includes(draft.value.provider)) {
        void loadRevisions()
        if (draft.value.branch) void loadCommits()
      }
    } else if (wasEditing) {
      draft.value = { provider: 'hf', repo_id: '', branch: '', commit: '', datasetName: '', versionLabel: '' }
      revisionOptions.value = []
      commitOptions.value = []
      wasEditing = false
    }
    void loadExternalSources()
    return
  }
  errorMessage.value = ''
}, { immediate: true })

watch(externalSources, (sources) => {
  if (activeExternalSource.value) return
  if (draft.value.provider === 'hf' || draft.value.provider === 'modelscope') return
  if (!props.editSeed && !sources.some(source => source.provider === draft.value.provider)) draft.value.provider = 'hf'
})

watch(() => props.projectId, () => {
  externalSources.value = []
  if (visible.value) void loadExternalSources()
})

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
  if (running.value || (result && !result.valid)) return
  if (!props.projectId) {
    errorMessage.value = t('training_core.datasetList.import.validation.projectMissing', '缺少项目上下文，无法导入')
    return
  }
  if (props.editSeed?.target && !draft.value.versionLabel.trim()) { errorMessage.value = t('training_core.datasetDetail.importSource.versionRequired', '请输入新版本号'); return }
  running.value = true
  errorMessage.value = ''
  const repoId = draft.value.repo_id.trim()
  try {
    const response = await apiCall<ImportResult>(
      client => client.post<ImportResult>(
        props.editSeed?.target && !props.editSeed.replaceRun ? trainingEndpoints.datasets.updateDatasetImport(props.projectId, props.editSeed.target.datasetId, props.editSeed.target.versionId) : props.editSeed ? trainingEndpoints.datasets.modifyDatasetImport(props.projectId, props.editSeed.runId) : trainingEndpoints.datasets.createDatasetImport(props.projectId),
        {
          provider: draft.value.provider,
          repo_id: repoId,
          // 选了具体提交就按提交导入，否则跟随分支最新；两者都留空时发空串，
          // 由后端按 provider 默认分支归一（HF=main、ModelScope=master），
          // 前端不得替 provider 预设分支名。
          revision: draft.value.commit.trim() || draft.value.branch.trim() || '',
          dataset_name: draft.value.datasetName.trim() || deriveName(repoId),
          version_label: draft.value.versionLabel.trim(),
          ...(props.editSeed?.target && !props.editSeed.replaceRun ? { branch_id: props.editSeed.target.branchId } : {}),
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
