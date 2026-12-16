<script setup lang="ts">
import { computed, inject, onMounted, onUnmounted, shallowRef, watch } from 'vue'
import { routeLocationKey } from 'vue-router'
import EditorOpenProgressDialog from './components/EditorOpenProgressDialog.vue'
import { exchangeWorkspaceSession, type WorkspaceIdeTicket } from './composables/workspaceSession.ts'
import { useWorkspaceApi, workspaceErrorMessage, workspaceErrorStatus } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'
import { useWorkspacePolling } from './composables/useWorkspacePolling.ts'

interface Workspace {
  id: string
  name: string
  state: string
  version: number
  last_activity_at?: string | null
}

interface PrivateEditorResult { workspace: Workspace | null }

const props = defineProps<{ projectId: string; repositoryId?: string }>()
const route = inject(routeLocationKey, null)
const repositoryId = computed(() => route && Object.prototype.hasOwnProperty.call(route.query, 'repository_id') ? route.query.repository_id : props.repositoryId)
const repositorySelectionValid = computed(() => repositoryId.value === undefined || typeof repositoryId.value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(repositoryId.value))
function selectedRepository(): string | undefined {
  return repositorySelectionValid.value && typeof repositoryId.value === 'string' ? repositoryId.value : undefined
}
function editorRequest(): { repository_id?: string } {
  return selectedRepository() ? { repository_id: selectedRepository() } : {}
}
const { apiCall, hasPermission, notify } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const phase = shallowRef<'loading' | 'ready' | 'starting' | 'empty' | 'no-permission' | 'error'>('loading')
const workspaces = shallowRef<Workspace[]>([])
const errorMessage = shallowRef('')
const openingStep = shallowRef<1 | 2 | 3 | 4>(1)
const showPrivacyHint = shallowRef(false)
let openingRun = 0
let ticketIssuedForRun: number | null = null
// 启动锁按 (run, workspace) 作用域：同一 run 内会话可能经历
// failed→删除→重建，新会话必须能独立提交一次启动；仅当同一 run 针对
// 同一会话重复进入 stopped 分支时去重，避免轮询期间重复提交
let startRequestedFor: { run: number; workspaceId: string } | null = null
let failedRecoveries = 0
let refreshRequestController: AbortController | null = null
let refreshRequestId = 0
const activeWorkspace = computed(() => workspaces.value.find(item => item.state !== 'deleted') || null)
const canWrite = computed(() => hasPermission('plugin.training-workspace.workspace.write'))
let destroyed = false
const lifecyclePolling = useWorkspacePolling(() => refresh(), {
  baseDelayMs: 1_000,
  maxDelayMs: 15_000,
  onInactive: () => refreshRequestController?.abort(),
})

async function refresh(): Promise<void> {
  if (destroyed) return
  if (!repositorySelectionValid.value) { phase.value = 'error'; errorMessage.value = t('training_workspace.editor.messages.invalidRepository'); return }
  if (!canWrite.value) {
    clearPoll()
    phase.value = 'no-permission'
    errorMessage.value = ''
    return
  }
  const requestId = ++refreshRequestId
  refreshRequestController?.abort()
  const controller = new AbortController()
  refreshRequestController = controller
  try {
    const result = await apiCall<PrivateEditorResult>(
      client => client.get(workspaceEndpoints.privateEditor(props.projectId, selectedRepository()), { signal: controller.signal }),
      true,
    )
    if (destroyed || requestId !== refreshRequestId) return
    workspaces.value = result.workspace ? [result.workspace] : []
    const workspace = activeWorkspace.value
    if (!workspace) {
      if (phase.value !== 'starting') {
        phase.value = 'empty'
        return
      }
      // 打开过程中会话消失 = 失败残留的删除清理已完成（墓碑）；
      // 在限次内触发重建 POST，超限则报错避免 provisioning 持续失败时死循环
      if (failedRecoveries >= 2) {
        phase.value = 'error'
        errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
        return
      }
      failedRecoveries += 1
      await continueOpening(openingRun, null)
      return
    } else if (phase.value === 'starting') {
      await continueOpening(openingRun, workspace)
    } else {
      phase.value = 'ready'
    }
    errorMessage.value = ''
  } catch (error: unknown) {
    if (destroyed || controller.signal.aborted || requestId !== refreshRequestId) return
    phase.value = 'error'
    errorMessage.value = editorErrorMessage(error)
  } finally {
    if (refreshRequestController === controller) refreshRequestController = null
  }
}

function clearPoll(): void {
  lifecyclePolling.cancel()
}

function schedulePoll(): void {
  lifecyclePolling.schedule(!destroyed && phase.value === 'starting')
}

async function openEditor(): Promise<void> {
  if (phase.value === 'starting' || !repositorySelectionValid.value) return
  const run = ++openingRun
  lifecyclePolling.reset()
  ticketIssuedForRun = null
  startRequestedFor = null
  failedRecoveries = 0
  await continueOpening(run, activeWorkspace.value)
}

function isCurrentRun(run: number): boolean {
  return !destroyed && run === openingRun
}

function showOpeningError(run: number, error: unknown): void {
  if (!isCurrentRun(run)) return
  phase.value = 'error'
  errorMessage.value = editorErrorMessage(error)
}

function editorErrorMessage(error: unknown): string {
  const message = workspaceErrorMessage(
    error,
    t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。'),
  )
  if (message === 'default runtime pool is not configured or unavailable') {
    return t('training_workspace.editor.messages.runtimePoolUnavailable', '暂时没有可用的编辑运行环境，请联系管理员完成配置后重试。')
  }
  if (message === 'training_workspace.repository_mismatch') return t('training_workspace.editor.messages.repositoryMismatch')
  if (message === 'training_workspace.repository_selection_required') return t('training_workspace.editor.messages.selectRepository')
  if (message === 'training_workspace.repository_unavailable') return t('training_workspace.editor.messages.repositoryUnavailable')
  if (workspaceErrorStatus(error) === 403) return t('training_workspace.editor.states.noPermissionTitle')
  return t('training_workspace.editor.messages.unavailable')
}

async function continueOpening(run: number, workspace: Workspace | null): Promise<void> {
  if (!isCurrentRun(run)) return
  if (!canWrite.value) {
    phase.value = 'no-permission'
    return
  }
  if (!workspace) {
    phase.value = 'starting'
    openingStep.value = 1
    showPrivacyHint.value = true
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest()),
        true,
      )
      if (!isCurrentRun(run)) return
      openingStep.value = 2
      workspaces.value = result.workspace ? [result.workspace] : []
      await continueOpening(run, result.workspace)
    } catch (error: unknown) {
      showOpeningError(run, error)
    }
    return
  }
  if (['running', 'idle'].includes(workspace.state)) {
    await issueIdeTicket(run, workspace)
    return
  }
  if (workspace.state === 'stopped' || workspace.state === 'dormant') {
    const startLatch = startRequestedFor
    if (startLatch !== null && startLatch.run === run && startLatch.workspaceId === workspace.id) {
      schedulePoll()
      return
    }
    phase.value = 'starting'
    openingStep.value = 2
    showPrivacyHint.value = false
    startRequestedFor = { run, workspaceId: workspace.id }
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest()),
        true,
      )
      if (!isCurrentRun(run)) return
      workspaces.value = result.workspace ? [result.workspace] : []
      notify(t('training_workspace.editor.messages.resuming', '正在恢复你的专属编辑环境'), 'info')
      await continueOpening(run, result.workspace)
    } catch (error: unknown) {
      if (isCurrentRun(run)) startRequestedFor = null
      showOpeningError(run, error)
    }
    return
  }
  if (workspace.state === 'failed') {
    // 失败残留会话：后端发起删除清理（failed→deleting）；删除完成（会话消失）后
    // 由轮询路径在限次内触发重建 POST。限制恢复次数，防止 provisioning 持续失败时无限循环
    if (failedRecoveries >= 2) {
      phase.value = 'error'
      errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
      return
    }
    failedRecoveries += 1
    phase.value = 'starting'
    openingStep.value = 2
    showPrivacyHint.value = false
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest()),
        true,
      )
      if (!isCurrentRun(run)) return
      workspaces.value = result.workspace ? [result.workspace] : []
      notify(t('training_workspace.editor.messages.resuming', '正在恢复你的专属编辑环境'), 'info')
      await continueOpening(run, result.workspace)
    } catch (error) {
      showOpeningError(run, error)
    }
    return
  }
  phase.value = 'starting'
  openingStep.value = 2
  showPrivacyHint.value = false
  schedulePoll()
}

async function issueIdeTicket(run: number, workspace: Workspace): Promise<void> {
  if (!isCurrentRun(run) || ticketIssuedForRun === run) return
  clearPoll()
  ticketIssuedForRun = run
  try {
    phase.value = 'starting'
    openingStep.value = 3
    showPrivacyHint.value = false
    const ticket = await apiCall<WorkspaceIdeTicket>(
      client => client.post(workspaceEndpoints.privateEditorTicket(props.projectId), editorRequest()),
      true,
    )
    if (!isCurrentRun(run)) return
    openingStep.value = 4
    await exchangeWorkspaceSession(workspace.id, ticket)
  } catch (error: unknown) {
    if (isCurrentRun(run)) ticketIssuedForRun = null
    showOpeningError(run, error)
  }
}

function cancelOpening(): void {
  openingRun += 1
  refreshRequestController?.abort()
  ticketIssuedForRun = null
  startRequestedFor = null
  failedRecoveries = 0
  clearPoll()
  phase.value = !canWrite.value ? 'no-permission' : (activeWorkspace.value ? 'ready' : 'empty')
  showPrivacyHint.value = false
  notify(t('training_workspace.editor.messages.cancelled', '已取消打开编辑器'), 'info')
}

onMounted(() => {
  void refresh()
})
watch(() => [props.projectId, repositoryId.value, canWrite.value] as const, () => {
  openingRun++; refreshRequestId++; refreshRequestController?.abort(); clearPoll()
  ticketIssuedForRun = null; startRequestedFor = null; failedRecoveries = 0; workspaces.value = []
  phase.value = 'loading'; errorMessage.value = ''
  void refresh()
}, { flush: 'sync' })
onUnmounted(() => {
  destroyed = true
  refreshRequestController?.abort()
  clearPoll()
})
</script>

<template>
  <v-container fluid class="workspace-editor-entry">
    <header class="workspace-editor-entry__header">
      <div>
        <p class="workspace-editor-entry__breadcrumb">{{ t('training_workspace.editor.breadcrumb', '训练项目 / 代码') }}</p>
        <div class="workspace-editor-entry__title-row">
          <span class="workspace-editor-entry__icon" aria-hidden="true"><v-icon icon="mdi-code-tags" /></span>
          <div>
            <h1 class="workspace-editor-entry__title">{{ t('training_workspace.editor.title', '编辑代码') }}</h1>
          </div>
        </div>
      </div>
    </header>

    <v-card v-if="phase === 'loading'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-progress-circular indeterminate color="primary" size="28" />
        <span>{{ t('training_workspace.editor.states.loading', '正在检查你的编辑环境…') }}</span>
      </v-card-text>
    </v-card>

    <v-card v-else-if="phase === 'empty'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-icon icon="mdi-code-tags-check" size="42" color="primary" />
        <h2 class="text-subtitle-1">{{ t('training_workspace.editor.states.emptyTitle', '编辑环境尚未准备好') }}</h2>
        <p class="text-body-2 text-medium-emphasis">{{ t('training_workspace.editor.states.emptyText', '管理员配置完成后，编辑代码会自动恢复你的专属会话。') }}</p>
        <div class="workspace-editor-entry__state-actions">
          <v-btn color="primary" prepend-icon="mdi-code-tags" :disabled="!canWrite" @click="openEditor">{{ t('training_workspace.editor.actions.start', '开始编辑') }}</v-btn>
          <v-btn variant="tonal" prepend-icon="mdi-refresh" @click="phase = 'loading'; void refresh()">{{ t('training_workspace.editor.actions.checkAgain', '重新检查') }}</v-btn>
        </div>
      </v-card-text>
    </v-card>

    <v-card v-else-if="phase === 'no-permission'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-icon icon="mdi-lock-outline" size="42" color="warning" />
        <h2 class="text-subtitle-1">{{ t('training_workspace.editor.states.noPermissionTitle', '没有打开编辑环境的权限') }}</h2>
        <p class="text-body-2 text-medium-emphasis">{{ t('training_workspace.editor.states.noPermissionText', '你可以查看项目上下文，但需要编辑会话权限才能创建、启动或打开专属编辑环境。') }}</p>
      </v-card-text>
    </v-card>

    <v-card v-else-if="phase === 'error'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-icon icon="mdi-alert-circle-outline" size="42" color="error" />
        <h2 class="text-subtitle-1">{{ t('training_workspace.editor.states.errorTitle', '暂时无法打开编辑环境') }}</h2>
        <p class="text-body-2 text-medium-emphasis">{{ errorMessage }}</p>
        <v-btn color="primary" prepend-icon="mdi-refresh" @click="phase = 'loading'; void refresh()">{{ t('training_workspace.editor.actions.retry', '重试') }}</v-btn>
      </v-card-text>
    </v-card>

    <v-card v-else variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__ready">
        <div class="workspace-editor-entry__ready-copy">
          <span class="workspace-editor-entry__ready-icon"><v-icon icon="mdi-account-lock-outline" /></span>
          <div>
            <h2 class="text-subtitle-1 mb-1">{{ t('training_workspace.editor.ready.title', '你的专属编辑环境') }}</h2>
            <p class="text-body-2 text-medium-emphasis mb-0">{{ t('training_workspace.editor.ready.text', '自动恢复最近一次会话，编辑状态与文件仅本人可见。') }}</p>
          </div>
        </div>
        <v-btn color="primary" size="large" prepend-icon="mdi-open-in-new" :loading="phase === 'starting'" :disabled="phase === 'starting' || !canWrite" @click="openEditor">
          {{ activeWorkspace && ['running', 'idle'].includes(activeWorkspace.state)
            ? t('training_workspace.editor.actions.continue', '继续编辑')
            : t('training_workspace.editor.actions.prepare', '准备编辑环境') }}
        </v-btn>
      </v-card-text>
    </v-card>

    <EditorOpenProgressDialog
      :model-value="phase === 'starting'"
      :step="openingStep"
      :show-privacy-hint="showPrivacyHint"
      @update:model-value="value => { if (!value) cancelOpening() }"
      @cancel="cancelOpening"
    />
  </v-container>
</template>

<style scoped>
.workspace-editor-entry { max-width: var(--sm-page-max-width, 1600px); margin: 0 auto; }
.workspace-editor-entry__header { margin-bottom: 20px; }
.workspace-editor-entry__breadcrumb { margin: 0 0 8px; color: rgba(var(--v-theme-on-surface), 0.58); font-size: 12px; }
.workspace-editor-entry__title-row { display: flex; align-items: center; gap: 12px; }
.workspace-editor-entry__icon,
.workspace-editor-entry__ready-icon { display: inline-flex; align-items: center; justify-content: center; color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), 0.1); }
.workspace-editor-entry__icon { width: 48px; height: 48px; border: 1px solid rgba(var(--v-theme-primary), 0.18); border-radius: var(--sm-radius, 8px); }
.workspace-editor-entry__title { margin: 0; color: rgb(var(--v-theme-on-background)); font-size: 24px; font-weight: 750; line-height: 1.2; }
.workspace-editor-entry__subtitle { margin: 4px 0 0; color: rgba(var(--v-theme-on-surface), 0.64); font-size: 13px; }
.workspace-editor-entry__card { overflow: hidden; }
.workspace-editor-entry__state { display: grid; justify-items: center; gap: 10px; padding: 72px 24px; text-align: center; }
.workspace-editor-entry__state p { max-width: 540px; margin: 0; }
.workspace-editor-entry__state-actions { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; }
.workspace-editor-entry__ready { display: flex; align-items: center; justify-content: space-between; gap: 24px; padding: 28px; }
.workspace-editor-entry__ready-copy { display: flex; align-items: center; gap: 14px; }
.workspace-editor-entry__ready-icon { width: 48px; height: 48px; border-radius: 10px; }
@media (max-width: 600px) {
  .workspace-editor-entry__ready { align-items: stretch; flex-direction: column; }
  .workspace-editor-entry__ready .v-btn { width: 100%; }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
