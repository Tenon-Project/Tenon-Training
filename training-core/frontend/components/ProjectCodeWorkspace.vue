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
        v-if="actions.repository.value && !addContext"
        class="project-code-workspace__toolbar"
        :repository="workspace.repository.value || actions.repository.value"
        :branches="workspace.branches.value"
        :commits="workspace.commits.value"
        :selected-branch="workspace.selectedBranch.value"
        :selected-commit="workspace.selectedCommit.value"
        :selected-commit-row="workspace.selectedCommitRow.value"
        :branches-loading="workspace.branchesLoading.value"
        :branches-has-more="workspace.branchesHasMore.value"
        :commits-loading="workspace.commitsLoading.value"
        :can-open-editor="actions.canOpenEditor.value && workspace.repository.value?.can_edit === true"
        :opening-editor="actions.openingEditor.value"
        :show-credential-entry="true"
        :hide-branch="false"
        :hide-repository="true"
        :repository-options="showFileLayout ? [] : repositoryOptions"
        :selected-repository-id="workspace.selectedRepositoryId.value"
        :can-add-files="canAddFiles"
        :show-go-to-file="Boolean(workspace.selectedCommit.value && workspace.treeReady.value)"
        @add-files="openAddFiles"
        @go-to-file="focusRepositorySearch"
        @select-repository="onSelectRepository"
        @select-branch="onSelectBranch"
        @select-commit="onSelectCommit"
        @edit="openWorkspaceEditor"
        @open-credentials="openCredentials"
      />

      <div v-if="inferenceSourceLink && !addContext" class="d-flex justify-end mb-2">
        <v-btn size="small" variant="text" prepend-icon="mdi-brain" data-testid="workspace-ai-source"
          :to="inferenceSourceLink">
          {{ t('training_core.codeWorkspace.actions.inferenceSource', 'AI 模型来源') }}
        </v-btn>
      </div>

      <div v-if="actions.repository.value && !workspace.branchesLoading.value && !workspace.branchesError.value" ref="layoutElement" class="project-code-workspace__layout" :class="{ 'project-code-workspace__layout--file': showFileLayout, 'project-code-workspace__layout--upload': addContext?.mode === 'upload' }" :style="showFileLayout ? layoutStyle : undefined">
        <CodeRepositoryTree
          v-if="showFileLayout" ref="repositoryTree" :hide-branch="!addContext"
          :repositories="repositoryOptions"
          :repository-id="workspace.selectedRepositoryId.value" @select-repository="onSelectRepository"
          :branches="workspace.branches.value" :branch="workspace.selectedBranch.value" :commit="workspace.selectedCommit.value"
          :trees="workspace.treeByPath.value" :selected-path="editContext?.file.path || workspace.file.value?.path || workspace.currentPath.value"
          :loading="!workspace.treeReady.value && workspace.browsingLoading.value"
          :loading-paths="workspace.sidebarLoading.value" :error-paths="workspace.sidebarErrors.value"
          :search-scope="`${projectId}:${workspace.selectedRepositoryId.value}:${workspace.selectedBranch.value}:${workspace.selectedCommit.value}`"
          :search-entries="workspace.searchTree" :open-search-entry="openSearchEntry"
          @select-branch="onSelectBranch" @load-directory="workspace.loadSidebarDirectory" @open-file="openTreeFile"
        />
        <div class="project-code-workspace__main">
          <nav v-if="!addContext && !historyOpen && (workspace.currentPath.value || workspace.file.value || editContext)" class="project-code-workspace__path" :aria-label="t('training_core.codeWorkspace.fields.path', '文件路径')">
            <button type="button" class="project-code-workspace__path-link" :aria-label="t('training_core.codeWorkspace.actions.backToRoot', '返回根目录')" :title="t('training_core.codeWorkspace.actions.backToRoot', '返回根目录')" @click="openTreeDirectory('')"><v-icon icon="mdi-folder-home-outline" size="18" aria-hidden="true" /></button>
            <template v-for="part in workspace.breadcrumbs.value" :key="part.path">
              <span aria-hidden="true">/</span><button type="button" class="project-code-workspace__path-link" @click="openTreeDirectory(part.path)">{{ part.name }}</button>
            </template>
            <template v-if="editContext || workspace.file.value"><span aria-hidden="true">/</span><strong>{{ (editContext?.file.path || workspace.file.value?.path || '').split('/').at(-1) }}</strong></template>
          </nav>
          <div class="project-code-workspace__shell" :class="{ 'project-code-workspace__shell--file': Boolean(addContext?.mode === 'create' || editContext || (!addContext && workspace.file.value)) && !historyOpen }">
        <RepositoryAddFiles v-if="addContext" ref="addEditor"
          :mode="addContext.mode" :project-id="addContext.projectId" :repository-id="addContext.repositoryId"
          :repository-name="addContext.repositoryName" :branch="addContext.branch" :base-commit="addContext.baseCommit"
          :directory="addContext.directory" :allowed="canAddCurrentContext"
          @cancel="addContext = null" @saved="onFilesAdded" />
        <template v-else-if="!historyOpen">
          <div v-if="!editContext && (activeCommit || workspace.commits.value.length)" class="project-code-workspace__commit-wrap">
            <div class="project-code-workspace__commit-banner">
              <div v-if="activeCommit" class="project-code-workspace__commit-left">
                <PluginUserAvatar v-if="activeCommit.author_kind === 'user'" :size="20" :seed="activeCommit.author_name" :src="activeCommit.author_avatar || ''" :alt="activeCommit.author_name" />
                <span v-else class="project-code-workspace__commit-avatar" aria-hidden="true">{{ activeCommit.author_kind === 'system' ? 'S' : authorInitial(activeCommit.author_name) }}</span>
                <strong v-if="activeCommit.author_name" class="project-code-workspace__commit-author">{{ activeCommit.author_kind === 'system' ? t('training_core.codeWorkspace.commit.systemAuthor', '系统') : activeCommit.author_name }}</strong>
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
                  @click="openHistory"
                >
                  <v-icon icon="mdi-history" size="15" aria-hidden="true" />
                  <span>{{ t('training_core.codeWorkspace.commit.count', '{count} 次提交', { count: workspace.commits.value.length }) }}</span>
                </button>
              </div>
            </div>

            <pre v-if="commitBodyText && commitMessageExpanded" class="project-code-workspace__commit-body">{{ commitBodyText }}</pre>
          </div>

          <CodeInlineEditor
            v-if="editContext"
            ref="inlineEditor"
            :project-id="editContext.projectId"
            :repository-id="editContext.repositoryId"
            :branch="editContext.branch"
            :file="editContext.file"
            :allowed="canEditCurrentContext"
            @cancel="editContext = null"
            @saved="onFileSaved"
          />
          <CodeFilePanel
            v-else
            :can-edit-file="canEditFile"
            :persistent-tree="true"
            :compact-directory="!showFileLayout"
            @edit-file="openInlineEditor"
            class="project-code-workspace__files"
            :entries="workspace.entries.value"
            :current-path="workspace.currentPath.value"
            :breadcrumbs="workspace.breadcrumbs.value"
            :file="workspace.file.value"
            :loading="workspace.treeLoading.value || (!workspace.treeReady.value && workspace.browsingLoading.value)"
            :tree-ready="workspace.treeReady.value"
            :empty-repository="workspace.emptyRepository.value || workspace.emptyBranch.value"
            :file-loading="workspace.fileLoading.value"
            :error-message="workspace.treeError.value || workspace.fileError.value || workspace.commitsError.value"
            :repository-name="actions.repositoryLabel(actions.repository.value)"
            @open-directory="openTreeDirectory"
            @open-file="openTreeFile"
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
              @click="openTreeFile(workspace.readmeEntry.value.path)"
            >
              <v-icon icon="mdi-file-eye-outline" size="14" aria-hidden="true" />
              <span>{{ t('training_core.codeWorkspace.readme.openFile', '查看源文件') }}</span>
            </button>
          </template>
        </DatasetCardMarkdown>
      </section>
        </div>
      </div>

      <v-dialog v-model="searchDialog" max-width="560" :aria-label="t('training_core.codeWorkspace.add.goToFile', '转到文件')" @after-enter="repositorySearch?.focusSearch()">
        <v-card v-if="searchDialog" class="project-code-workspace__search-dialog">
          <div class="project-code-workspace__search-title">
            <strong>{{ t('training_core.codeWorkspace.add.goToFile', '转到文件') }}</strong>
            <v-btn icon="mdi-close" size="small" variant="text" :aria-label="t('training_core.common.actions.close', '关闭')" @click="searchDialog = false" />
          </div>
          <CodeRepositoryTree
            ref="repositorySearch" search-only hide-branch
            :branches="workspace.branches.value" :branch="workspace.selectedBranch.value" :commit="workspace.selectedCommit.value"
            :trees="workspace.treeByPath.value" :selected-path="workspace.currentPath.value"
            :loading="!workspace.treeReady.value && workspace.browsingLoading.value" :loading-paths="workspace.sidebarLoading.value" :error-paths="workspace.sidebarErrors.value"
            :search-scope="`${projectId}:${workspace.selectedRepositoryId.value}:${workspace.selectedBranch.value}:${workspace.selectedCommit.value}`"
            :search-entries="workspace.searchTree" :open-search-entry="openRepositorySearchEntry"
          />
        </v-card>
      </v-dialog>
    </template>

    <CodeEmptyState
      v-else-if="!workspace.loading.value && !workspace.errorMessage.value && provisioningStatus"
      :illustration="provisioningStatus === 'provisioning_failed' ? 'error' : 'waiting'"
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
      illustration="no-repository"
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
    <v-dialog :model-value="actions.openingEditor.value && !actions.editorComponent.value" persistent max-width="420">
      <v-card class="pa-6 text-center" role="status" aria-live="polite">
        <v-progress-circular indeterminate color="primary" size="32" class="mx-auto mb-4" />
        <p class="text-subtitle-1">{{ t('training_core.codeWorkspace.state.openingEditor') }}</p>
        <v-card-actions class="justify-center"><v-btn variant="outlined" @click="actions.closeEditor">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn></v-card-actions>
      </v-card>
    </v-dialog>
    <component
      :is="actions.editorComponent.value"
      v-if="actions.editorComponent.value"
      :project-id="projectId"
      :repository-id="actions.editorRepositoryId.value"
      :take-editor-tab="actions.takeEditorTab"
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
import { PluginUserAvatar } from '@tenon/plugin-ui'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { formatTime } from '../composables/useFormatting.ts'
import type { CodeTreeEntry } from '../composables/codeDeliveryParsers.ts'
import { useCodeWorkspace } from '../composables/useCodeWorkspace.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { parseManagedRepositoryOperation, parseManagedRepositoryOperations } from '../composables/managedRepositoryParsers.ts'
import { useCodeRepositoryActions } from '../composables/useCodeRepositoryActions.ts'
import RepositoryAddFiles from './code/RepositoryAddFiles.vue'
import CodeRepositoryHeader from './code/CodeRepositoryHeader.vue'
import CodeRepositoryTree from './code/CodeRepositoryTree.vue'
import CodeCommitList from './code/CodeCommitList.vue'
import CodeFilePanel from './code/CodeFilePanel.vue'
import CodeInlineEditor from './code/CodeInlineEditor.vue'
import { editableCodeText } from '../utils/codeFileEditing.ts'
import type { CodeFileContent } from '../composables/codeDeliveryParsers.ts'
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

const inferenceSourceLink = computed(() => {
  const path = actions.inferenceSourcePath.value
  const repositoryId = workspace.selectedRepositoryId.value
  if (!props.active || !path || !repositoryId) return null
  return { path, query: { tab: 'personal', projectId: props.projectId, repositoryId } }
})


const inlineEditor = ref<InstanceType<typeof CodeInlineEditor> | null>(null)
const repositoryTree = ref<InstanceType<typeof CodeRepositoryTree> | null>(null)
const repositorySearch = ref<InstanceType<typeof CodeRepositoryTree> | null>(null)
const searchDialog = ref(false)
const historyOpen = ref(false)
const repositoryOptions = computed(() => workspace.repositories.value.filter(item => item.status === 'active').map(item => ({ title: actions.repositoryLabel(item), value: item.id })))
const addEditor = ref<InstanceType<typeof RepositoryAddFiles> | null>(null)
const addContext=ref<{mode:'create'|'upload';projectId:string;repositoryId:string;repositoryName:string;branch:string;baseCommit:string;directory:string}|null>(null)
const emptyRepository = computed(() => workspace.emptyRepository.value && Boolean(workspace.repository.value?.default_branch))
const canAddFiles=computed(()=>Boolean(props.active&&actions.canEditFile.value&&workspace.repository.value?.can_add_files===true
  &&workspace.repository.value?.managed===true&&!workspace.branchesLoading.value&&!workspace.branchesError.value
  &&!workspace.commitsLoading.value&&!workspace.commitsError.value&&
  ((workspace.treeReady.value&&workspace.selectedBranch.value&&workspace.selectedCommit.value&&workspace.isLatestCommit.value)||emptyRepository.value)))
const canAddCurrentContext=computed(()=>Boolean(addContext.value&&props.active&&actions.canEditFile.value
  &&workspace.repository.value?.can_add_files===true&&workspace.repository.value?.managed===true
  &&addContext.value.projectId===props.projectId&&addContext.value.repositoryId===workspace.repository.value?.id))
async function openAddFiles(mode:'create'|'upload'):Promise<void>{
  if(!canAddFiles.value||!await allowNavigation())return
  const repository=workspace.repository.value
  if(!repository)return
  historyOpen.value=false
  addContext.value={mode,projectId:props.projectId,repositoryId:repository.id,repositoryName:actions.repositoryLabel(repository),
    branch:workspace.selectedBranch.value||repository.default_branch,baseCommit:workspace.selectedCommit.value,directory:workspace.currentPath.value}
}
async function onFilesAdded(_commit:string,branch:string,paths:string[]):Promise<void>{
  const current=addContext.value
  addContext.value=null
  if(!current||!props.active||current.projectId!==props.projectId||current.repositoryId!==workspace.repository.value?.id)return
  await workspace.refreshAddedFiles(branch,paths)
  emit('changed',props.projectId)
}
const editContext = ref<{ projectId: string; repositoryId: string; branch: string; file: CodeFileContent } | null>(null)
const showFileLayout = computed(() => Boolean(!historyOpen.value && (
  editContext.value || addContext.value?.mode === 'create'
  || (!addContext.value && (workspace.file.value || workspace.fileLoading.value))
)))
async function focusRepositorySearch(): Promise<void> {
  if (showFileLayout.value) {
    await repositoryTree.value?.focusSearch()
    return
  }
  if (!await allowNavigation()) return
  searchDialog.value = true
  await nextTick()
  await repositorySearch.value?.focusSearch()
}
const canEditFile = computed(() => Boolean(props.active && actions.canEditFile.value && workspace.repository.value?.can_edit
  && workspace.treeReady.value && !workspace.commitsLoading.value && !workspace.commitsError.value
  && workspace.selectedBranch.value && workspace.isLatestCommit.value && !workspace.fileLoading.value
  && workspace.file.value?.commit === workspace.selectedCommit.value && editableCodeText(workspace.file.value) !== null))
const canEditCurrentContext = computed(() => Boolean(editContext.value && props.active && actions.canEditFile.value
  && workspace.repository.value?.can_edit && props.projectId === editContext.value.projectId
  && workspace.repository.value.id === editContext.value.repositoryId && workspace.selectedBranch.value === editContext.value.branch
  && workspace.selectedCommit.value === editContext.value.file.commit && workspace.isLatestCommit.value))
function openInlineEditor(): void {
  const file = workspace.file.value
  const repository = workspace.repository.value
  if (!canEditFile.value || !file || !repository) return
  editContext.value = { projectId: props.projectId, repositoryId: repository.id, branch: workspace.selectedBranch.value, file }
}
async function allowNavigation(): Promise<boolean> {
  if(addContext.value){
    if(!await addEditor.value?.allowNavigation()) return false
    addContext.value=null
  }
  if (!editContext.value) return true
  if (!await inlineEditor.value?.allowNavigation()) return false
  editContext.value = null
  return true
}
async function onFileSaved(_commit: string, path: string): Promise<void> {
  const current = editContext.value
  editContext.value = null
  if (!current || current.projectId !== props.projectId || !props.active) return
  await workspace.refreshCommittedFile(current.branch, path)
  emit('changed', props.projectId)
}
async function openSearchEntry(entry: CodeTreeEntry): Promise<boolean> {
  if (!await allowNavigation()) return false
  historyOpen.value = false
  return workspace.openSearchEntry(entry)
}
async function openRepositorySearchEntry(entry: CodeTreeEntry): Promise<boolean> {
  const opened = await openSearchEntry(entry)
  if (opened) searchDialog.value = false
  return opened
}
async function openTreeFile(path: string): Promise<void> {
  if (!await allowNavigation()) return
  historyOpen.value = false
  await workspace.openFile(path)
}
async function openTreeDirectory(path: string): Promise<void> {
  if (!await allowNavigation()) return
  historyOpen.value = false
  await workspace.openDirectory(path)
}
async function openWorkspaceEditor(): Promise<void> {
  // Keep the ordinary click synchronous until the tab is reserved. Dirty-file
  // confirmation still takes precedence over navigation.
  if ((addContext.value || editContext.value) && !await allowNavigation()) return
  await actions.openEditor(actions.repository.value?.id)
}
async function openHistory(): Promise<void> {
  if (await allowNavigation()) historyOpen.value = true
}
const stopNavigationGuard = router?.beforeEach?.((to, from) => to.fullPath === from.fullPath || allowNavigation())

const layoutElement = ref<HTMLElement | null>(null)
const availableHeight = ref<number | null>(null)
const layoutStyle = computed(() => availableHeight.value === null ? {} : { '--repo-available-height': `${availableHeight.value}px` })
let layoutObserver: ResizeObserver | undefined
let measureFrame = 0
function measureLayout(): void {
  if (!layoutElement.value || !props.active || !showFileLayout.value) return
  cancelAnimationFrame(measureFrame)
  measureFrame = requestAnimationFrame(() => {
    if (!layoutElement.value || !props.active || !showFileLayout.value) return
    const rect = layoutElement.value.getBoundingClientRect()
    if (!rect.width) return
    const viewport = window.visualViewport?.height || window.innerHeight
    // Leave breathing room below the actual host toolbar and project tabs.
    availableHeight.value = Math.max(300, Math.floor(viewport - Math.max(0, rect.top) - 28))
  })
}
watch(layoutElement, (element, previous) => {
  layoutObserver?.disconnect()
  if (previous) { window.removeEventListener('resize', measureLayout); window.visualViewport?.removeEventListener('resize', measureLayout) }
  if (!element) return
  if (typeof ResizeObserver !== 'undefined') {
    layoutObserver = new ResizeObserver(measureLayout)
    if (element.parentElement) layoutObserver.observe(element.parentElement)
    if (element.previousElementSibling) layoutObserver.observe(element.previousElementSibling)
  }
  window.addEventListener('resize', measureLayout)
  window.visualViewport?.addEventListener('resize', measureLayout)
  measureLayout()
}, { flush: 'post' })
watch(activeRef, active => { if (active) measureLayout() }, { flush: 'post' })
watch(showFileLayout, open => {
  if (open) measureLayout()
  else availableHeight.value = null
}, { flush: 'post' })

const operationsDialog = ref(false)
const retrying = ref(false)
let retrySerial = 0
watch([activeRef, projectIdRef], () => {
  ++retrySerial
  retrying.value = false
  operationsDialog.value = false
  searchDialog.value = false
}, { flush: 'sync' })

const commitMessageExpanded = ref(false)
const shaCopied = ref(false)
let shaCopiedTimer: ReturnType<typeof setTimeout> | null = null

const provisioningStatus = computed(() =>
  workspace.provisioningRepository.value?.status
  || (workspace.provisioningFailed.value ? 'provisioning_failed' : ''),
)

const activeCommit = computed(() => workspace.selectedCommitRow.value)

const commitBodyText = computed(() => {
  const commit = activeCommit.value
  if (!commit?.message) return ''
  const lines = commit.message.replace(/\r\n?/g, '\n').split('\n')
  return lines.slice(1).join('\n').trim()
})

const isHistoricalCommit = computed(() =>
  Boolean(activeCommit.value && workspace.historicalSelection.value),
)

const showReadmeCard = computed(() =>
  Boolean(
    actions.repository.value
    && !workspace.branchesLoading.value
    && !workspace.branchesError.value
    && !historyOpen.value && !addContext.value
    && !workspace.file.value
    && !workspace.fileLoading.value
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

async function onSelectRepository(id: string): Promise<void> {
  if (!await allowNavigation()) return
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.selectRepository(id)
}
async function onSelectBranch(branch: string): Promise<void> {
  if (!await allowNavigation()) return
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.selectBranch(branch)
}

async function onSelectCommit(sha: string): Promise<void> {
  if (!await allowNavigation()) return
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.selectCommit(sha)
}

async function onResetToLatest(): Promise<void> {
  if (!await allowNavigation()) return
  historyOpen.value = false
  commitMessageExpanded.value = false
  await workspace.resetToLatestCommit()
}

async function reloadCommits(): Promise<void> {
  await workspace.refreshHead()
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
  if (await allowNavigation()) await workspace.load()
}


/** 打开 Git 访问凭据页，并带上当前项目以便新建令牌时预填。 */
async function openCredentials(): Promise<void> {
  if (!await allowNavigation()) return
  void router.push({
    path: '/plugins/training-core/git-credentials',
    query: props.projectId ? { project_id: props.projectId } : {},
  })
}

async function retryFilePanel(): Promise<void> {
  await workspace.retryTree()
}

let headRefreshTimer: ReturnType<typeof setInterval> | undefined
function refreshVisibleHead(): void {
  if (!props.active || editContext.value || addContext.value || searchDialog.value
    || document.visibilityState === 'hidden') return
  if (!workspace.repository.value) {
    if (!workspace.loading.value && (provisioningStatus.value !== 'provisioning_failed' || workspace.codePlatformUnavailable.value)) {
      void workspace.load()
    }
    return
  }
  void workspace.refreshHead()
}
onMounted(() => {
  window.addEventListener('focus', refreshVisibleHead)
  document.addEventListener('visibilitychange', refreshVisibleHead)
  headRefreshTimer = setInterval(refreshVisibleHead, 30000)
})

onBeforeUnmount(() => {
  if (headRefreshTimer) clearInterval(headRefreshTimer)
  window.removeEventListener('focus', refreshVisibleHead)
  document.removeEventListener('visibilitychange', refreshVisibleHead)
  layoutObserver?.disconnect()
  cancelAnimationFrame(measureFrame)
  window.removeEventListener('resize', measureLayout)
  window.visualViewport?.removeEventListener('resize', measureLayout)
  stopNavigationGuard?.()
  ++retrySerial
  if (shaCopiedTimer) clearTimeout(shaCopiedTimer)
  workspace.dispose()
})

defineExpose({
  refresh: async () => {
    if (!editContext.value && !addContext.value) {
      if (workspace.repository.value && workspace.selectedBranch.value) await workspace.refreshHead()
      else await workspace.load()
    }
  },
})
</script>

<style scoped>
.project-code-workspace {
  container: repo-code / inline-size;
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

.project-code-workspace__layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  min-inline-size: 0;
}
.project-code-workspace__layout--file {
  display: grid;
  grid-template-columns: minmax(190px, 238px) minmax(0, 1fr);
  gap: 18px;
  align-items: stretch;
  min-inline-size: 0;
  block-size: var(--repo-available-height, max(360px, calc(100dvh - 250px)));
  min-block-size: 0;
}
.project-code-workspace__main { min-inline-size: 0; min-block-size: 0; display: flex; flex-direction: column; gap: 10px; }
.project-code-workspace__layout--file .project-code-workspace__main { overflow: auto; overscroll-behavior: contain; }
.project-code-workspace__path { flex: none; }
.project-code-workspace__path { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; min-inline-size: 0; color: rgba(var(--v-theme-on-surface), .66); font-size: 13px; }
.project-code-workspace__path-link { color: rgb(var(--v-theme-primary)); min-block-size: 28px; overflow-wrap: anywhere; text-align: start; font-weight: 550; }
.project-code-workspace__path-link:hover { text-decoration: underline; }
.project-code-workspace__path strong { min-inline-size: 0; overflow-wrap: anywhere; color: rgb(var(--v-theme-on-surface)); }
.project-code-workspace__edit-branch { display: inline-flex; align-items: center; gap: 5px; margin-inline-start: auto; overflow-wrap: anywhere; }
@container repo-code (max-width: 680px) {
  .project-code-workspace__layout--file { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto minmax(300px, 1fr); gap: 10px; min-block-size: 360px; }
  .project-code-workspace__layout--file .project-code-workspace__main { min-block-size: 300px; }
  .project-code-workspace__layout--file:has(.repo-tree__body--open) { block-size: auto; grid-template-rows: auto auto; }
  .project-code-workspace__layout--file:has(.repo-tree__body--open) .project-code-workspace__main {
    block-size: max(300px, calc(var(--repo-available-height, 500px) - 56px));
  }
}

.project-code-workspace__shell {
  display: flex;
  flex-direction: column;
  flex: none;
  min-inline-size: 0;
  min-block-size: 0;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  box-shadow: var(--sm-shadow, none);
}

.project-code-workspace__shell--file { flex: 1 1 0; overflow: hidden; }
.project-code-workspace__shell--file .project-code-workspace__files { flex: 1 1 0; min-block-size: 0; }
.project-code-workspace__commit-wrap {
  flex: none;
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
  flex-shrink: 1;
  min-width: 0;
  max-width: 100%;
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
.project-code-workspace__search-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px 0;
  font-size: 14px;
}
.project-code-workspace__search-dialog { min-inline-size: 0; }
/* Upload is a document-style workflow: let the page scroll naturally
   through selected files and commit fields instead of clipping a nested pane. */
.project-code-workspace__layout--upload { block-size:auto; align-items:start; }
.project-code-workspace__layout--upload .project-code-workspace__main { overflow:visible; min-block-size:0; }
.project-code-workspace__layout--upload .project-code-workspace__shell { overflow:visible; }
.project-code-workspace__layout--upload :deep(.repo-tree) { align-self:stretch; }
@container repo-code (max-width: 680px) {
  .project-code-workspace__layout--upload { grid-template-rows:auto auto; min-block-size:0; }
}
</style>
