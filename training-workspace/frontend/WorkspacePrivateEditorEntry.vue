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
  storage_recovery_mode?: boolean
  storage_logical_bytes?: number | null
  desired_disk_bytes?: number | null
  storage_status?: string | null
}

interface PrivateEditorResult { workspace: Workspace | null }

const props = defineProps<{ projectId: string; repositoryId?: string; embedded?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const route = inject(routeLocationKey, null)
const repositoryId = computed(() => !props.embedded && route && Object.prototype.hasOwnProperty.call(route.query, 'repository_id') ? route.query.repository_id : props.repositoryId)
const repositorySelectionValid = computed(() => repositoryId.value === undefined || typeof repositoryId.value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(repositoryId.value))
function selectedRepository(): string | undefined {
  return repositorySelectionValid.value && typeof repositoryId.value === 'string' ? repositoryId.value : undefined
}
function editorRequest(): { repository_id?: string } {
  return selectedRepository() ? { repository_id: selectedRepository() } : {}
}
const { apiCall, hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const phase = shallowRef<'loading' | 'starting' | 'no-permission' | 'error'>('loading')
const workspaces = shallowRef<Workspace[]>([])
const conflict = shallowRef<Workspace | null>(null)
let stoppingId = ''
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
let ticketRetries = 0
let refreshRequestController: AbortController | null = null
let refreshRequestId = 0
let operationController = new AbortController()
let openingDeadline: ReturnType<typeof setTimeout> | undefined
const OPEN_TIMEOUT_MS = 180_000
const activeWorkspace = computed(() => workspaces.value.find(item => item.state !== 'deleted') || null)
const storageRecovery = computed(() => {
  const w = activeWorkspace.value
  return w?.storage_recovery_mode === true || (!!w && ['stopped', 'dormant', 'starting'].includes(w.state)
    && w.storage_status === 'over_limit' && typeof w.storage_logical_bytes === 'number'
    && typeof w.desired_disk_bytes === 'number' && w.storage_logical_bytes >= w.desired_disk_bytes)
})
const canWrite = computed(() => hasPermission('plugin.training-workspace.workspace.write'))
let destroyed = false
let waitingForWorkspace = false
const lifecyclePolling = useWorkspacePolling(async () => {
  if (phase.value === 'loading' || (phase.value === 'starting' && waitingForWorkspace)) await refresh()
}, {
  baseDelayMs: 1_000,
  maxDelayMs: 15_000,
  onInactive: () => refreshRequestController?.abort(),
})

async function refresh(): Promise<void> {
  if (destroyed) return
  if (!repositorySelectionValid.value) { phase.value = 'error'; errorMessage.value = t('training_workspace.editor.messages.invalidRepository'); clearDeadline(); return }
  if (!canWrite.value) {
    clearPoll()
    phase.value = 'no-permission'
    errorMessage.value = t('training_workspace.editor.states.noPermissionTitle', '没有打开编辑环境的权限')
    clearDeadline()
    return
  }
  const requestId = ++refreshRequestId
  refreshRequestController?.abort()
  const controller = new AbortController()
  refreshRequestController = controller
  try {
    const result = await apiCall<PrivateEditorResult>(
      client => client.get(workspaceEndpoints.privateEditor(props.projectId, stoppingId ? undefined : selectedRepository()), { signal: controller.signal }),
      true,
    )
    if (destroyed || requestId !== refreshRequestId) return
    if (stoppingId) {
      if (result.workspace?.id !== stoppingId || ['stopped', 'dormant'].includes(result.workspace.state)) {
        resetOpening()
        return
      }
      if (result.workspace.state !== 'stopping') throw new Error('stop failed')
      schedulePoll()
      return
    }
    workspaces.value = result.workspace ? [result.workspace] : []
    const workspace = activeWorkspace.value
    if (phase.value !== 'starting') {
      await openEditor()
      return
    }
    if (!workspace && failedRecoveries === 0) {
      phase.value = 'error'
      errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
      clearDeadline()
      return
    }
    await continueOpening(openingRun, workspace)
  } catch (error: unknown) {
    if (destroyed || controller.signal.aborted || requestId !== refreshRequestId) return
    await showOpeningError(openingRun, error)
  } finally {
    if (refreshRequestController === controller) refreshRequestController = null
  }
}

function clearDeadline(): void {
  if (openingDeadline !== undefined) clearTimeout(openingDeadline)
  openingDeadline = undefined
}

async function switchWorkspace(): Promise<void> {
  const current = conflict.value
  if (!current || !selectedRepository() || !canWrite.value) return
  const run = openingRun
  conflict.value = null
  phase.value = 'starting'
  errorMessage.value = ''
  stoppingId = current.id
  armDeadline()
  try {
    await apiCall(client => client.post(workspaceEndpoints.privateEditor(props.projectId), {
      ...editorRequest(), stop_workspace_id: current.id, expected_version: current.version,
    }, { signal: operationController.signal }), true)
    if (isCurrentRun(run)) await refresh()
  } catch (error) {
    await showOpeningError(run, error)
  }
}

function resetOpening(): void {
  stoppingId = ''
  conflict.value = null
  openingRun++; refreshRequestId++
  refreshRequestController?.abort(); operationController.abort(); operationController = new AbortController()
  clearPoll(); clearDeadline()
  ticketIssuedForRun = null; startRequestedFor = null; failedRecoveries = 0; ticketRetries = 0; workspaces.value = []
  phase.value = 'loading'; errorMessage.value = ''; openingStep.value = 1
  showPrivacyHint.value = false
  armDeadline()
  void refresh()
}

function armDeadline(): void {
  clearDeadline()
  openingDeadline = setTimeout(() => {
    openingRun++; refreshRequestId++; refreshRequestController?.abort(); operationController.abort(); clearPoll()
    phase.value = 'error'; errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
  }, OPEN_TIMEOUT_MS)
}

function clearPoll(): void {
  waitingForWorkspace = false
  lifecyclePolling.cancel()
}

function schedulePoll(): void {
  waitingForWorkspace = true
  lifecyclePolling.schedule(!destroyed && phase.value === 'starting')
}

async function openEditor(): Promise<void> {
  if (phase.value === 'starting' || !repositorySelectionValid.value) return
  const run = ++openingRun
  waitingForWorkspace = false
  lifecyclePolling.reset()
  ticketIssuedForRun = null
  startRequestedFor = null
  failedRecoveries = 0
  ticketRetries = 0
  await continueOpening(run, activeWorkspace.value)
}

function isCurrentRun(run: number): boolean {
  return !destroyed && run === openingRun
}

async function showOpeningError(run: number, error: unknown): Promise<void> {
  if (!isCurrentRun(run)) return
  clearPoll()
  if (selectedRepository() && workspaceErrorMessage(error) === 'training_workspace.repository_mismatch') {
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.get(workspaceEndpoints.privateEditor(props.projectId), { signal: operationController.signal }), true,
      )
      if (!isCurrentRun(run)) return
      conflict.value = result.workspace
    } catch (readError) {
      if (!isCurrentRun(run)) return
      error = readError
    }
  }
  phase.value = 'error'
  errorMessage.value = editorErrorMessage(error)
  clearDeadline()
}

function editorErrorMessage(error: unknown): string {
  const message = workspaceErrorMessage(
    error,
    t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。'),
  )
  if (message === 'default runtime pool is not configured or unavailable') {
    return t('training_workspace.editor.messages.runtimePoolUnavailable', '暂时没有可用的编辑运行环境，请联系管理员完成配置后重试。')
  }
  if (message === 'storage backend does not support an enforceable capacity change') {
    return t('training_workspace.environment.capacityUnsupported', '当前节点的存储后端不支持安全调整容量，文件已保留。请联系管理员。')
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
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest(), { signal: operationController.signal }),
        true,
      )
      if (!isCurrentRun(run)) return
      openingStep.value = 2
      workspaces.value = result.workspace ? [result.workspace] : []
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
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
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest(), { signal: operationController.signal }),
        true,
      )
      if (!isCurrentRun(run)) return
      workspaces.value = result.workspace ? [result.workspace] : []
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
    } catch (error: unknown) {
      if (isCurrentRun(run)) startRequestedFor = null
      showOpeningError(run, error)
    }
    return
  }
  if (workspace.state === 'failed') {
    if (failedRecoveries >= 2) {
      phase.value = 'error'
      errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
      clearDeadline()
      return
    }
    failedRecoveries += 1
    phase.value = 'starting'
    openingStep.value = 2
    showPrivacyHint.value = false
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest(), { signal: operationController.signal }),
        true,
      )
      if (!isCurrentRun(run)) return
      workspaces.value = result.workspace ? [result.workspace] : []
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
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
      client => client.post(workspaceEndpoints.privateEditorTicket(props.projectId), editorRequest(), { signal: operationController.signal }),
      true,
    )
    if (!isCurrentRun(run)) return
    openingStep.value = 4
    await exchangeWorkspaceSession(workspace.id, ticket)
    clearDeadline()
  } catch (error: unknown) {
    if (!isCurrentRun(run)) return
    ticketIssuedForRun = null
    const status = workspaceErrorStatus(error)
    if (openingStep.value === 3 && status !== null && [409, 500, 502, 503, 504].includes(status) && ticketRetries < 9) {
      ticketRetries += 1
      openingStep.value = 2
      schedulePoll()
      return
    }
    showOpeningError(run, error)
  }
}

function cancelOpening(): void {
  if (phase.value !== 'starting' && phase.value !== 'loading' && !props.embedded && !conflict.value) return
  conflict.value = null
  openingRun++
  refreshRequestId++
  refreshRequestController?.abort()
  operationController.abort()
  clearDeadline()
  ticketIssuedForRun = null
  startRequestedFor = null
  failedRecoveries = 0
  clearPoll()
  phase.value = 'error'
  errorMessage.value = t('training_workspace.editor.messages.cancelled', '已取消打开编辑器')
  showPrivacyHint.value = false
  if (props.embedded) emit('close')
}

onMounted(resetOpening)
watch(() => [props.projectId, repositoryId.value, canWrite.value] as const, resetOpening, { flush: 'sync' })
onUnmounted(() => {
  destroyed = true
  refreshRequestController?.abort()
  operationController.abort()
  clearDeadline()
  clearPoll()
})
</script>

<template>
  <v-container v-if="!embedded && !conflict" fluid class="workspace-editor-entry">
    <v-card v-if="phase === 'loading'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-progress-circular indeterminate color="primary" size="28" />
        <span>{{ t('training_workspace.editor.states.loading', '正在检查你的编辑环境…') }}</span>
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
        <v-btn color="primary" prepend-icon="mdi-refresh" @click="resetOpening">{{ t('training_workspace.editor.actions.retry', '重试') }}</v-btn>
      </v-card-text>
    </v-card>

  </v-container>
  <EditorOpenProgressDialog
      :switching="!!conflict"
      @switch-workspace="switchWorkspace"
      :model-value="!!conflict || embedded || phase === 'starting'"
      :error-message="(conflict || embedded) && ['error', 'no-permission'].includes(phase) ? errorMessage : ''"
      :can-retry="phase !== 'no-permission'"
      @retry="resetOpening"
      :step="openingStep"
      :show-privacy-hint="showPrivacyHint"
      :storage-recovery="storageRecovery"
      @update:model-value="value => { if (!value) cancelOpening() }"
      @cancel="cancelOpening"
    />
</template>

<style scoped>
.workspace-editor-entry__state { display: grid; justify-items: center; gap: 12px; padding: 32px; text-align: center; }
</style>
