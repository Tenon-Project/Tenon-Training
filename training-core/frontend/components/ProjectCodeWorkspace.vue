<template>
  <section class="project-code-workspace">
    <v-progress-linear v-if="workspace.loading.value" indeterminate height="2" color="primary" class="mb-3" />

    <v-alert v-if="workspace.errorMessage.value" type="error" variant="tonal" density="compact" class="mb-3">
      <div class="project-code-workspace__alert">
        <span>{{ workspace.errorMessage.value }}</span>
        <v-btn size="small" variant="text" @click="workspace.load()">{{ t('training_core.codeWorkspace.actions.retry') }}</v-btn>
      </div>
    </v-alert>

    <template v-else-if="workspace.ready.value && actions.repository.value">
      <v-alert v-if="workspace.branchesError.value" type="warning" variant="tonal" density="compact" class="mb-3" role="alert">
        <div class="project-code-workspace__alert">
          <span>{{ workspace.branchesError.value }}</span>
          <v-btn size="small" variant="text" @click="workspace.load()">{{ t('training_core.codeWorkspace.actions.retry') }}</v-btn>
        </div>
      </v-alert>

      <CodeRepositoryHeader
        v-if="actions.repository.value"
        class="project-code-workspace__toolbar"
        :repository="actions.repository.value"
        :branches="workspace.branches.value"
        :commits="workspace.commits.value"
        :selected-branch="workspace.selectedBranch.value"
        :selected-commit="workspace.selectedCommit.value"
        :selected-commit-row="workspace.selectedCommitRow.value"
        :branches-loading="workspace.branchesLoading.value"
        :commits-loading="workspace.commitsLoading.value"
        :can-open-editor="actions.canOpenEditor.value && workspace.repository.value?.can_edit === true"
        :opening-editor="actions.openingEditor.value"
        :show-credential-entry="true"
        @select-branch="onSelectBranch"
        @select-commit="onSelectCommit"
        @edit="actions.openEditor(actions.repository.value?.id)"
        @open-credentials="openCredentials"
      />

      <div
        v-if="actions.repository.value && !workspace.branchesLoading.value && !workspace.branchesError.value"
        class="project-code-workspace__shell"
      >
        <template v-if="!historyOpen">
          <div v-if="activeCommit || workspace.commits.value.length" class="project-code-workspace__commit-wrap">
            <div class="project-code-workspace__commit-banner">
              <div v-if="activeCommit" class="project-code-workspace__commit-left">
                <span class="project-code-workspace__commit-avatar" aria-hidden="true">{{ authorInitial(activeCommit.author_name) }}</span>
                <strong v-if="activeCommit.author_name" class="project-code-workspace__commit-author">{{ activeCommit.author_name }}</strong>
                <span class="project-code-workspace__commit-subject" :title="activeCommit.subject">
                  {{ activeCommit.subject || t('training_core.codeWorkspace.commit.noSubject') }}
                </span>
                <button
                  v-if="commitBodyText"
                  type="button"
                  class="project-code-workspace__commit-more"
                  :aria-expanded="commitMessageExpanded"
                  :title="t('training_core.codeWorkspace.commit.toggleDetail', '展开提交详情')"
                  @click="commitMessageExpanded = !commitMessageExpanded"
                >
                  <v-icon :icon="commitMessageExpanded ? 'mdi-chevron-up' : 'mdi-dots-horizontal'" size="14" aria-hidden="true" />
                </button>
                <v-chip
                  v-if="isHistoricalCommit"
                  size="x-small"
                  variant="tonal"
                  color="warning"
                >
                  {{ t('training_core.codeWorkspace.commit.historicalBadge', '历史提交') }}
                </v-chip>
                <button
                  v-if="isHistoricalCommit"
                  type="button"
                  class="project-code-workspace__latest-btn"
                  @click="onResetToLatest"
                >
                  <v-icon icon="mdi-restore" size="13" aria-hidden="true" />
                  <span>{{ t('training_core.codeWorkspace.commit.backToLatest', '回到最新') }}</span>
                </button>
              </div>
              <div v-else class="project-code-workspace__commit-left" />

              <div class="project-code-workspace__commit-right">
                <button
                  v-if="activeCommit?.short_sha"
                  type="button"
                  class="project-code-workspace__commit-sha-btn"
                  :class="{ 'project-code-workspace__commit-sha-btn--copied': shaCopied }"
                  :title="t('training_core.codeWorkspace.actions.copySha', '复制完整提交 SHA')"
                  @click="copyCommitSha(activeCommit.sha)"
                >
                  <code class="project-code-workspace__commit-sha">{{ activeCommit.short_sha }}</code>
                  <v-icon :icon="shaCopied ? 'mdi-check' : 'mdi-content-copy'" size="12" aria-hidden="true" />
                </button>
                <time v-if="activeCommit?.committed_at" class="project-code-workspace__commit-time">{{ formatTime(activeCommit.committed_at) }}</time>
                <button
                  type="button"
                  class="project-code-workspace__history-btn"
                  @click="historyOpen = true"
                >
                  <v-icon icon="mdi-history" size="15" aria-hidden="true" />
                  <span>{{ t('training_core.codeWorkspace.commit.count', '{count} 次提交', { count: workspace.commits.value.length }) }}</span>
                </button>
              </div>
            </div>

            <pre v-if="commitBodyText && commitMessageExpanded" class="project-code-workspace__commit-body">{{ commitBodyText }}</pre>
          </div>

          <CodeFilePanel
            class="project-code-workspace__files"
            :entries="workspace.entries.value"
            :current-path="workspace.currentPath.value"
            :breadcrumbs="workspace.breadcrumbs.value"
            :file="workspace.file.value"
            :loading="workspace.treeLoading.value"
            :file-loading="workspace.fileLoading.value"
            :error-message="workspace.treeError.value || workspace.fileError.value"
            :repository-name="actions.repositoryLabel(actions.repository.value)"
            @open-directory="workspace.openDirectory"
            @open-file="workspace.openFile"
            @close-file="workspace.closeFile"
            @retry="retryFilePanel"
          />
        </template>

        <CodeCommitList
          v-else
          class="project-code-workspace__commits"
          :commits="workspace.commits.value"
          :selected-commit="workspace.selectedCommit.value"
          :loading="workspace.commitsLoading.value"
          :error-message="workspace.commitsError.value"
          closable
          @select="onSelectCommit"
          @refresh="reloadCommits"
          @close="historyOpen = false"
        />
      </div>

      <section
        v-if="showReadmeCard"
        class="project-code-workspace__readme-wrap"
        :aria-label="workspace.readmeEntry.value?.name || 'README'"
      >
        <div v-if="workspace.readmeLoading.value" class="project-code-workspace__readme-loading">
          <v-progress-circular indeterminate size="16" width="2" color="primary" />
          <span>{{ t('training_core.codeWorkspace.readme.loading', '正在加载说明文档...') }}</span>
        </div>
        <DatasetCardMarkdown
          v-else-if="workspace.readmeContent.value !== null && workspace.readmeEntry.value"
          class="project-code-workspace__readme"
          :source="workspace.readmeContent.value"
          :title="workspace.readmeEntry.value.name"
        >
          <template #actions>
            <button
              type="button"
              class="project-code-workspace__readme-open"
              @click="workspace.openFile(workspace.readmeEntry.value.path)"
            >
              <v-icon icon="mdi-file-eye-outline" size="14" aria-hidden="true" />
              <span>{{ t('training_core.codeWorkspace.readme.openFile', '查看源文件') }}</span>
            </button>
          </template>
        </DatasetCardMarkdown>
      </section>
    </template>

    <CodeEmptyState
      v-else-if="!workspace.loading.value && !workspace.errorMessage.value && provisioningStatus"
      :icon="provisioningStatus === 'provisioning_failed' ? 'mdi-alert-circle-outline' : 'mdi-progress-wrench'"
      :title="provisioningStatus === 'provisioning_failed'
        ? t(workspace.codePlatformUnavailable.value
          ? 'training_core.codeWorkspace.operations.errors.provider_unavailable'
          : 'training_core.codeWorkspace.operations.errors.provisioning_failed')
        : t('training_core.codeWorkspace.status.provisioning')"
      :description="provisioningStatus === 'provisioning' ? t('training_core.codeWorkspace.hints.provisioningDescription') : ''"
    >
      <template #actions>
        <v-btn
          v-if="actions.canManage.value && provisioningStatus === 'provisioning_failed'"
          color="primary"
          size="small"
          rounded="lg"
          :loading="retrying"
          :disabled="retrying || workspace.loading.value"
          @click="retryProvisioning"
        >
          {{ t('training_core.common.actions.retry') }}
        </v-btn>
        <v-btn
          variant="tonal"
          size="small"
          rounded="lg"
          prepend-icon="mdi-refresh"
          :loading="workspace.loading.value"
          :disabled="workspace.loading.value"
          @click="refreshAll"
        >
          {{ t('training_core.codeWorkspace.actions.refreshStatus') }}
        </v-btn>
        <v-btn
          v-if="actions.canManage.value"
          variant="text"
          size="small"
          rounded="lg"
          prepend-icon="mdi-playlist-check"
          @click="operationsDialog = true"
        >
          {{ t('training_core.codeWorkspace.actions.viewOperations') }}
        </v-btn>
      </template>
    </CodeEmptyState>

    <CodeEmptyState
      v-else-if="!workspace.loading.value && !workspace.errorMessage.value"
      icon="mdi-book-outline"
      :title="t('training_core.codeWorkspace.empty.autoProvisionTitle')"
      :description="t('training_core.codeWorkspace.empty.autoProvisionDescription')"
    >
      <template #actions>
        <v-btn
          variant="tonal"
          size="small"
          rounded="lg"
          prepend-icon="mdi-refresh"
          :loading="workspace.loading.value"
          :disabled="workspace.loading.value"
          @click="refreshAll"
        >
          {{ t('training_core.codeWorkspace.actions.refreshStatus') }}
        </v-btn>
        <v-btn
          v-if="actions.canManage.value"
          variant="outlined"
          size="small"
          rounded="lg"
          prepend-icon="mdi-playlist-check"
          @click="operationsDialog = true"
        >
          {{ t('training_core.codeWorkspace.actions.viewOperations') }}
        </v-btn>
      </template>
    </CodeEmptyState>

    <!-- 创建记录只作为异常诊断入口：正常流程下仓库由系统自动开通。 -->
    <component
      :is="actions.editorComponent.value"
      v-if="actions.editorComponent.value"
      :project-id="projectId"
      :repository-id="actions.editorRepositoryId.value"
      embedded
      @close="actions.closeEditor"
    />

    <CodeRepositoryOperationsDialog
      v-if="active"
      v-model="operationsDialog"
      :project-id="projectId"
      @changed="onRepositoryChanged"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { formatTime } from '../composables/useFormatting.ts'
import { useCodeWorkspace } from '../composables/useCodeWorkspace.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { parseManagedRepositoryOperation, parseManagedRepositoryOperations } from '../composables/managedRepositoryParsers.ts'
import { useCodeRepositoryActions } from '../composables/useCodeRepositoryActions.ts'
import CodeRepositoryHeader from './code/CodeRepositoryHeader.vue'
import CodeCommitList from './code/CodeCommitList.vue'
import CodeFilePanel from './code/CodeFilePanel.vue'
import CodeEmptyState from './code/CodeEmptyState.vue'
import CodeRepositoryOperationsDialog from './code/CodeRepositoryOperationsDialog.vue'
import DatasetCardMarkdown from './DatasetCardMarkdown.vue'

const props = withDefaults(defineProps<{
  projectId: string
  active?: boolean
}>(), { active: true })

const emit = defineEmits<{ changed: [projectId: string] }>()

const { t } = useTrainingI18n()
const { apiCall, showSuccess, showError } = useTrainingApi()
const router = useRouter()

const projectIdRef = computed(() => props.projectId)
const activeRef = computed(() => props.active)

const workspace = useCodeWorkspace({ projectId: projectIdRef, active: activeRef })

const actions = useCodeRepositoryActions({
  projectId: projectIdRef,
  active: activeRef,
  repositories: workspace.repositories,
})

const operationsDialog = ref(false)
const retrying = ref(false)
let retrySerial = 0
watch([activeRef, projectIdRef], () => {
  ++retrySerial
  retrying.value = false
  operationsDialog.value = false
}, { flush: 'sync' })

const historyOpen = ref(false)
const commitMessageExpanded = ref(false)
const shaCopied = ref(false)
let shaCopiedTimer: ReturnType<typeof setTimeout> | null = null

const provisioningStatus = computed(() =>
  workspace.provisioningRepository.value?.status
  || (workspace.provisioningFailed.value ? 'provisioning_failed' : ''),
)

const activeCommit = computed(() =>
  workspace.selectedCommitRow.value
  || workspace.commits.value.find(item => item.sha === workspace.selectedCommit.value)
  || workspace.commits.value[0]
  || null,
)

const commitBodyText = computed(() => {
  const commit = activeCommit.value
  if (!commit?.message) return ''
  const lines = commit.message.replace(/\r\n?/g, '\n').split('\n')
  return lines.slice(1).join('\n').trim()
})

const isHistoricalCommit = computed(() =>
  Boolean(activeCommit.value && workspace.commits.value.length > 1 && !workspace.isLatestCommit.value),
)

const showReadmeCard = computed(() =>
  Boolean(
    actions.repository.value
    && !workspace.branchesLoading.value
    && !workspace.branchesError.value
    && !historyOpen.value
    && !workspace.file.value
    && !workspace.treeLoading.value
    && !workspace.treeError.value
    && workspace.readmeEntry.value
    && (workspace.readmeLoading.value || workspace.readmeContent.value !== null),
  ),
)

function authorInitial(name: string | undefined): string {
  const trimmed = (name || '').trim()
  return (trimmed[0] || 'G').toUpperCase()
}

async function copyCommitSha(sha: string): Promise<void> {
  if (!sha || typeof navigator === 'undefined' || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(sha)
    shaCopied.value = true
    showSuccess(t('training_core.codeWorkspace.actions.shaCopied', '已复制提交 SHA'))
    if (shaCopiedTimer) clearTimeout(shaCopiedTimer)
    shaCopiedTimer = setTimeout(() => { shaCopied.value = false }, 1800)
  } catch {
    // clipboard unavailable
  }
}

async function onSelectBranch(branch: string): Promise<void> {
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.selectBranch(branch)
}

async function onSelectCommit(sha: string): Promise<void> {
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.selectCommit(sha)
}

async function onResetToLatest(): Promise<void> {
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.resetToLatestCommit()
}

async function reloadCommits(): Promise<void> {
  const branch = workspace.selectedBranch.value
  if (branch) await workspace.selectBranch(branch)
}

async function retryProvisioning(): Promise<void> {
  if (!props.active || !actions.canManage.value || retrying.value || provisioningStatus.value !== 'provisioning_failed') return
  const project = props.projectId
  const repository = workspace.provisioningRepository.value?.id
  const serial = ++retrySerial
  retrying.value = true
  try {
    const response = await apiCall<unknown>(client => client.get(trainingEndpoints.code.managedOperations(project, 1)), { silent: true })
    if (serial !== retrySerial || !actions.canManage.value || provisioningStatus.value !== 'provisioning_failed'
      || workspace.provisioningRepository.value?.id !== repository) return
    const { list, total } = parseManagedRepositoryOperations(response, project, 1)
    const candidates = list.filter(row => row.state === 'failed' && (!repository || row.repository_id === repository))
    if (candidates.length !== 1 || total !== list.length) {
      operationsDialog.value = true
      return
    }
    const operation = candidates[0]
    const result = await apiCall<unknown>(client => client.post(
      trainingEndpoints.code.managedRetry(project, operation.id), { expected_version: operation.version },
    ), { silent: true })
    if (serial !== retrySerial) return
    parseManagedRepositoryOperation(result, project, operation.id)
    await onRepositoryChanged()
  } catch {
    if (serial === retrySerial) showError(t('training_core.codeWorkspace.operations.retryFailed'))
  } finally {
    if (serial === retrySerial) retrying.value = false
  }
}

async function onRepositoryChanged(): Promise<void> {
  emit('changed', props.projectId)
  await workspace.load()
}

/** 刷新仓库目录；开通中的请求需要重新读取才能反映进展。 */
async function refreshAll(): Promise<void> {
  await workspace.load()
}


/** 打开 Git 访问凭据页，并带上当前项目以便新建令牌时预填。 */
function openCredentials(): void {
  void router.push({
    path: '/plugins/training-core/git-credentials',
    query: props.projectId ? { project_id: props.projectId } : {},
  })
}

async function retryFilePanel(): Promise<void> {
  if (workspace.currentPath.value) await workspace.openDirectory(workspace.currentPath.value)
  else if (workspace.selectedCommit.value) await workspace.selectCommit(workspace.selectedCommit.value)
}

onBeforeUnmount(() => {
  ++retrySerial
  if (shaCopiedTimer) clearTimeout(shaCopiedTimer)
  workspace.dispose()
})

defineExpose({
  refresh: async () => {
    await workspace.load()
  },
})
</script>

<style scoped>
.project-code-workspace {
  display: grid;
  gap: 14px;
  min-width: 0;
}

.project-code-workspace__alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.project-code-workspace__shell {
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  box-shadow: var(--sm-shadow, none);
}

.project-code-workspace__commit-wrap {
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
}

.project-code-workspace__commit-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 16px;
  min-height: 46px;
  padding: 8px 16px;
  font-size: 13px;
}

.project-code-workspace__commit-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
  flex: 1 1 280px;
}

.project-code-workspace__commit-avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: rgba(var(--v-theme-primary), 0.16);
  color: rgb(var(--v-theme-primary));
  font-size: 11px;
  font-weight: 700;
  flex-shrink: 0;
}

.project-code-workspace__commit-author {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}

.project-code-workspace__commit-subject {
  color: rgba(var(--v-theme-on-surface), 0.78);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
  max-width: 100%;
}

.project-code-workspace__commit-more {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 18px;
  padding: 0;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 4px;
  background: rgba(var(--v-theme-surface), 0.7);
  color: rgba(var(--v-theme-on-surface), 0.72);
  cursor: pointer;
}

.project-code-workspace__commit-more:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  color: rgb(var(--v-theme-primary));
}

.project-code-workspace__latest-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 8px;
  border: 1px solid rgba(var(--v-theme-primary), 0.35);
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
}

.project-code-workspace__latest-btn:hover {
  background: rgba(var(--v-theme-primary), 0.16);
}

.project-code-workspace__commit-body {
  margin: 0;
  padding: 8px 16px 10px 46px;
  border-top: 1px dashed rgba(var(--v-border-color), 0.14);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.project-code-workspace__commit-right {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
}

.project-code-workspace__commit-sha-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 7px;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.8);
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-code-workspace__commit-sha-btn:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  color: rgb(var(--v-theme-primary));
}

.project-code-workspace__commit-sha-btn--copied {
  border-color: rgba(var(--v-theme-success), 0.5);
  color: rgb(var(--v-theme-success));
}

.project-code-workspace__commit-sha {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-weight: 600;
  color: inherit;
}

.project-code-workspace__commit-time {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.project-code-workspace__history-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 9px;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-code-workspace__history-btn:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  background: rgba(var(--v-theme-primary), 0.06);
  color: rgb(var(--v-theme-primary));
}

.project-code-workspace__files,
.project-code-workspace__commits {
  min-width: 0;
}

.project-code-workspace__readme-wrap {
  min-width: 0;
}

.project-code-workspace__readme {
  border-radius: var(--sm-radius, 8px);
}

.project-code-workspace__readme-loading {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.65);
  font-size: 13px;
}

.project-code-workspace__readme-open {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 0;
  border-radius: 5px;
  padding: 2px 8px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}

.project-code-workspace__readme-open:hover {
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgb(var(--v-theme-primary));
}
</style>
