<template>
  <v-dialog v-model="visible" max-width="720" scrollable>
    <v-card>
      <v-card-title class="d-flex align-center ga-2">
        <v-icon color="primary">mdi-source-branch</v-icon>
        {{ t('training_core.jobSubmit.commitPicker.title', '选择代码提交') }}
      </v-card-title>
      <v-card-subtitle>
        {{ t('training_core.jobSubmit.commitPicker.subtitle', '选中提交后平台会自动生成不可变代码镜像，之后源仓库被强制推送也不影响本次训练。') }}
      </v-card-subtitle>

      <v-card-text>
        <v-alert v-if="!loadingRepositories && !repositories.length" type="info" variant="tonal" density="comfortable" class="mb-4">
          {{ t('training_core.jobSubmit.commitPicker.noRepository', '本项目还没有可用于选择提交的 Git 仓库。代码仓库开通完成后即可在这里选择分支与提交。') }}
        </v-alert>

        <v-select
          v-model="selectedRepositoryId"
          :items="repositoryOptions"
          item-title="title"
          item-value="value"
          :label="t('training_core.jobSubmit.commitPicker.fields.repository', '代码仓库')"
          :loading="loadingRepositories"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          class="mb-4"
          @update:model-value="onRepositoryChange"
        />

        <v-select
          v-model="selectedBranch"
          :items="branchOptions"
          item-title="title"
          item-value="value"
          :label="t('training_core.jobSubmit.commitPicker.fields.branch', '分支')"
          :loading="loadingBranches"
          :disabled="!selectedRepositoryId"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          class="mb-4"
          @update:model-value="onBranchChange"
        />

        <v-text-field
          v-model="searchQuery"
          density="compact"
          variant="outlined"
          hide-details
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.jobSubmit.commitPicker.searchPlaceholder', '搜索提交说明或 SHA')"
          class="mb-3"
        />

        <v-alert v-if="errorMessage" type="error" variant="tonal" density="compact" class="mb-3">{{ errorMessage }}</v-alert>

        <div v-if="loadingCommits" class="commit-picker__state">
          {{ t('training_core.common.loading', '加载中…') }}
        </div>
        <div v-else-if="!filteredCommits.length" class="commit-picker__state">
          {{ searchQuery.trim()
            ? t('training_core.jobSubmit.commitPicker.noMatch', '没有匹配的提交')
            : t('training_core.jobSubmit.commitPicker.empty', '该分支还没有提交') }}
        </div>
        <v-list v-else density="compact" class="commit-picker__list">
          <v-list-item
            v-for="commit in filteredCommits"
            :key="commit.sha"
            :active="commit.sha === selectedSha"
            color="primary"
            @click="selectedSha = commit.sha"
          >
            <template #prepend>
              <v-icon size="18">{{ commit.sha === selectedSha ? 'mdi-radiobox-marked' : 'mdi-radiobox-blank' }}</v-icon>
            </template>
            <v-list-item-title class="commit-picker__subject">{{ commit.subject || commit.short_sha }}</v-list-item-title>
            <v-list-item-subtitle>
              <span class="commit-picker__sha">{{ commit.short_sha }}</span>
              <span v-if="commit.author_name"> · {{ commit.author_name }}</span>
              <span v-if="commit.committed_at"> · {{ formatDate(commit.committed_at) }}</span>
            </v-list-item-subtitle>
          </v-list-item>
        </v-list>

        <v-alert v-if="selectedSha && existingSnapshotLabel" type="info" variant="tonal" density="compact" class="mt-3">
          {{ t('training_core.jobSubmit.commitPicker.reuseNotice', '该提交已有代码镜像，将直接复用：{label}', { label: existingSnapshotLabel }) }}
        </v-alert>
      </v-card-text>

      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" :disabled="submitting" @click="visible = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
        <v-btn color="primary" variant="flat" :loading="submitting" :disabled="!selectedSha" @click="confirm">
          {{ t('training_core.jobSubmit.commitPicker.confirm', '使用该提交') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

/** 仓库条目。 */
interface RepositoryItem {
  id: string
  name?: string
  status?: string
  can_browse_refs?: boolean
}

/** 分支条目。 */
interface BranchItem {
  name: string
  is_default?: boolean
}

/** 提交条目。 */
interface CommitItem {
  sha: string
  short_sha: string
  subject: string
  author_name: string
  committed_at: string
}

/** 镜像条目（用于提示复用）。 */
interface SnapshotItem {
  id: string
  commit_sha?: string | null
  ref?: string | null
  status: string
}

const props = defineProps<{
  modelValue: boolean
  projectId: string
  existingSnapshots: ReadonlyArray<SnapshotItem>
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (
    event: 'selected',
    payload: { snapshotId: string; commitSha: string; branch: string; label: string },
  ): void
}>()

const { t } = useTrainingI18n()
const { apiCall } = useTrainingApi()

/**
 * 把请求异常翻译成用户能行动的中文提示。
 *
 * 直接把 axios 的 ``Request failed with status code 503`` 抛给用户，既看不出
 * 原因也不知道该找谁处理；按状态码分类给出下一步动作。
 */
function describeLoadError(error: unknown, fallbackKey: string, fallbackText: string): string {
  const message = error instanceof Error ? error.message : ''
  if (message.includes('503')) {
    return t(
      'training_core.jobSubmit.commitPicker.errors.upstreamUnavailable',
      '代码平台暂时不可用，请联系管理员确认代码托管服务已启用',
    )
  }
  if (message.includes('403') || message.includes('404')) {
    return t(
      'training_core.jobSubmit.commitPicker.errors.repositoryForbidden',
      '无权访问该仓库，或仓库已被归档',
    )
  }
  if (message.includes('timeout') || message.includes('Network Error')) {
    return t(
      'training_core.jobSubmit.commitPicker.errors.network',
      '网络连接失败，请稍后重试',
    )
  }
  return message || t(fallbackKey, fallbackText)
}

const loadingRepositories = ref(false)
const loadingBranches = ref(false)
const loadingCommits = ref(false)
const submitting = ref(false)
const errorMessage = ref('')

const repositories = ref<RepositoryItem[]>([])
const branches = ref<BranchItem[]>([])
const commits = ref<CommitItem[]>([])
const selectedRepositoryId = ref('')
const selectedBranch = ref('')
const selectedSha = ref('')
const searchQuery = ref('')

const visible = computed({
  get: () => props.modelValue,
  set: value => emit('update:modelValue', value),
})

const repositoryOptions = computed(() =>
  repositories.value.map(repo => ({
    title: repo.name || repo.id.slice(0, 12),
    value: repo.id,
  })),
)

const branchOptions = computed(() =>
  branches.value.map(branch => ({
    title: branch.is_default
      ? `${branch.name}${t('training_core.jobSubmit.commitPicker.defaultBranchSuffix', '（默认）')}`
      : branch.name,
    value: branch.name,
  })),
)

const filteredCommits = computed<CommitItem[]>(() => {
  const query = searchQuery.value.trim().toLowerCase()
  if (!query) return commits.value
  return commits.value.filter(commit =>
    commit.sha.toLowerCase().includes(query)
    || commit.subject.toLowerCase().includes(query)
    || commit.author_name.toLowerCase().includes(query))
})

const existingSnapshotLabel = computed(() => {
  if (!selectedSha.value) return ''
  const hit = props.existingSnapshots.find(snapshot =>
    snapshot.status === 'ready'
    && String(snapshot.commit_sha || '').toLowerCase() === selectedSha.value.toLowerCase())
  return hit ? t('training_core.jobSubmit.commitPicker.existingSnapshot', '已就绪镜像') : ''
})

/** 格式化提交时间。 */
function formatDate(value: string): string {
  if (!value) return ''
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString()
}

/** 读取仓库列表。 */
async function loadRepositories(): Promise<void> {
  loadingRepositories.value = true
  errorMessage.value = ''
  try {
    const response = await apiCall<{ list: RepositoryItem[] }>(
      client => client.get<{ list: RepositoryItem[] }>(
        trainingEndpoints.code.repositories(props.projectId),
      ),
      { silent: true },
    )
    if (response === null) throw new Error('repositories')
    repositories.value = (response?.list ?? []).filter(repo =>
      repo.status === 'active' && repo.can_browse_refs !== false)
    if (repositories.value.length && !selectedRepositoryId.value) {
      selectedRepositoryId.value = repositories.value[0].id
      await onRepositoryChange()
    }
  } catch (error) {
    errorMessage.value = describeLoadError(
      error, 'training_core.jobSubmit.commitPicker.errors.repositories', '代码仓库加载失败',
    )
    repositories.value = []
  } finally {
    loadingRepositories.value = false
  }
}

/** 读取分支列表。 */
async function loadBranches(): Promise<void> {
  if (!selectedRepositoryId.value) return
  loadingBranches.value = true
  errorMessage.value = ''
  try {
    const response = await apiCall<{ list: BranchItem[]; default_branch?: string }>(
      client => client.get<{ list: BranchItem[]; default_branch?: string }>(
        trainingEndpoints.code.branches(selectedRepositoryId.value, props.projectId),
      ),
      { silent: true },
    )
    if (response === null) throw new Error('branches')
    branches.value = response?.list ?? []
    const preferred = response?.default_branch
      || branches.value.find(branch => branch.is_default)?.name
      || branches.value[0]?.name
      || ''
    selectedBranch.value = preferred
    await loadCommits()
  } catch (error) {
    errorMessage.value = describeLoadError(
      error, 'training_core.jobSubmit.commitPicker.errors.branches', '分支加载失败',
    )
    branches.value = []
    commits.value = []
  } finally {
    loadingBranches.value = false
  }
}

/** 读取提交列表。 */
async function loadCommits(): Promise<void> {
  if (!selectedRepositoryId.value || !selectedBranch.value) return
  loadingCommits.value = true
  errorMessage.value = ''
  try {
    const response = await apiCall<{ list: CommitItem[] }>(
      client => client.get<{ list: CommitItem[] }>(
        trainingEndpoints.code.commitHistory(selectedRepositoryId.value, props.projectId, {
          branch: selectedBranch.value,
          limit: 50,
        }),
      ),
      { silent: true },
    )
    if (response === null) throw new Error('commits')
    commits.value = response?.list ?? []
    selectedSha.value = commits.value[0]?.sha ?? ''
  } catch (error) {
    errorMessage.value = describeLoadError(
      error, 'training_core.jobSubmit.commitPicker.errors.commits', '提交加载失败',
    )
    commits.value = []
  } finally {
    loadingCommits.value = false
  }
}

/** 切换仓库时重载分支。 */
async function onRepositoryChange(): Promise<void> {
  selectedSha.value = ''
  commits.value = []
  await loadBranches()
}

/** 切换分支时重载提交。 */
async function onBranchChange(): Promise<void> {
  selectedSha.value = ''
  await loadCommits()
}

/** 确认选择，按提交生成或复用镜像。 */
async function confirm(): Promise<void> {
  if (!selectedSha.value) return
  submitting.value = true
  errorMessage.value = ''
  try {
    const response = await apiCall<Record<string, unknown>>(
      client => client.post<Record<string, unknown>>(
        trainingEndpoints.code.ensureCommitSnapshot(selectedRepositoryId.value),
        { commit_sha: selectedSha.value, branch_name: selectedBranch.value },
      ),
      { silent: true },
    )
    if (response === null) throw new Error('snapshot')
    const snapshotId = String(response?.id ?? '')
    if (!snapshotId) throw new Error(t('training_core.jobSubmit.commitPicker.errors.snapshot', '代码镜像创建失败'))
    const subject = commits.value.find(commit => commit.sha === selectedSha.value)?.subject ?? ''
    emit('selected', {
      snapshotId,
      commitSha: selectedSha.value,
      branch: selectedBranch.value,
      label: subject ? `${selectedBranch.value} / ${selectedSha.value.slice(0, 7)} · ${subject.slice(0, 60)}` : `${selectedBranch.value} / ${selectedSha.value.slice(0, 7)}`,
    })
    visible.value = false
  } catch (error) {
    errorMessage.value = describeLoadError(
      error, 'training_core.jobSubmit.commitPicker.errors.snapshot', '代码镜像创建失败',
    )
  } finally {
    submitting.value = false
  }
}

// 对话框可能在打开状态下直接挂载（例如从链接恢复），因此首次也要加载，
// 不能只依赖 modelValue 由 false 变 true。
watch(visible, value => {
  if (value) {
    selectedSha.value = ''
    searchQuery.value = ''
    if (!repositories.value.length) loadRepositories()
  }
}, { immediate: true })
</script>

<style scoped>
.commit-picker__state {
  padding: 24px 12px;
  text-align: center;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.commit-picker__list {
  max-height: 340px;
  overflow-y: auto;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 8px;
}

.commit-picker__subject {
  white-space: normal;
  font-size: 13px;
  line-height: 1.4;
}

.commit-picker__sha {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
</style>
