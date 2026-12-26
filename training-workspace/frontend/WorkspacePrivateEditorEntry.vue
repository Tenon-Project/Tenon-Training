<script setup lang="ts">
import { computed, inject, onMounted, onUnmounted, shallowRef, watch } from 'vue'
import { routeLocationKey } from 'vue-router'
import EditorOpenProgressDialog from './components/EditorOpenProgressDialog.vue'
import { exchangeWorkspaceSession, type WorkspaceIdeTicket } from './composables/workspaceSession.ts'
import { useWorkspaceApi, workspaceErrorMessage, workspaceErrorStatus, workspaceStorageQuotaError, workspaceRuntimeStartFailure, workspaceRuntimeStartError, type WorkspaceStorageQuotaError, type WorkspaceRuntimeStartFailure } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'
import { useWorkspacePolling } from './composables/useWorkspacePolling.ts'
import { renderEditorOpeningPage } from './composables/editorOpeningPage.ts'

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

interface PrivateEditorResult { workspace: Workspace | null; start_failure?: unknown; recovery_restart_required?: boolean; image_preparation?: { started_at: string; deadline_at: string } }

const props = defineProps<{ projectId: string; repositoryId?: string; embedded?: boolean; navigationWindow?: Window | null }>()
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
const phase = shallowRef<'loading' | 'starting' | 'no-permission' | 'error' | 'opened'>('loading')
const workspaces = shallowRef<Workspace[]>([])
const conflict = shallowRef<Workspace | null>(null)
let stoppingId = ''
const errorMessage = shallowRef('')
const quotaError = shallowRef<WorkspaceStorageQuotaError | null>(null)
const quotaSettings = computed(() => phase.value === 'error' && !!quotaError.value && hasPermission('plugin.manage'))
const openingStep = shallowRef<1 | 2 | 3 | 4>(1)
const showPrivacyHint = shallowRef(false)
const imagePreparing = shallowRef(false)
let openingRun = 0
let ticketIssuedForRun: number | null = null
let navigationWindow: Window | null = null
let navigationWatch: ReturnType<typeof setInterval> | undefined
let navigationSubmitted = false

function stopNavigationWatch(): void {
  if (navigationWatch !== undefined) clearInterval(navigationWatch)
  navigationWatch = undefined
}
function closePlaceholder(): void {
  stopNavigationWatch()
  try { if (navigationWindow && !navigationSubmitted && !navigationWindow.closed && navigationWindow.location.href === 'about:blank') navigationWindow.close() } catch { /* user navigated elsewhere */ }
  navigationWindow = null
}
function reserveNavigationWindow(): Window | null {
  let tab: Window | null = null
  try {
    tab = window.open('about:blank', '_blank')
    if (tab) {
      tab.opener = null
      renderEditorOpeningPage(tab, t('training_workspace.editor.states.loading', '正在检查你的编辑环境…'), t('training_workspace.editor.progress.status', '正在恢复或初始化编辑环境…'), document.documentElement.lang)
    }
    return tab
  } catch {
    try { tab?.close() } catch { /* unopened */ }
    return null
  }
}
function placeholderUsable(): boolean {
  try { return !!navigationWindow && !navigationWindow.closed && navigationWindow.location.href === 'about:blank' && navigationWindow.opener === null } catch { return false }
}
function failNavigation(): void {
  openingRun++; refreshRequestId++; refreshRequestController?.abort(); operationController.abort()
  clearPoll(); clearDeadline(); closePlaceholder()
  phase.value = 'error'
  quotaError.value = null
  errorMessage.value = t('training_workspace.editor.messages.popupUnavailable', '编辑器标签页未能打开或已关闭，请点击重试并允许打开新标签页。')
}
function watchPlaceholder(): void {
  stopNavigationWatch()
  navigationWatch = setInterval(() => {
    if (!navigationSubmitted && !placeholderUsable()) failNavigation()
  }, 250)
}
// 启动锁按 (run, workspace) 作用域：同一 run 内会话可能经历
// failed→删除→重建，新会话必须能独立提交一次启动；仅当同一 run 针对
// 同一会话重复进入 stopped 分支时去重，避免轮询期间重复提交
let startRequestedFor: { run: number; workspaceId: string; version: number } | null = null
let recoveryRestarted = false
let recoveryVerificationStartedAt: number | null = null
let failedRecoveries = 0
let explicitlyRetryCapacity = false
let ticketRetries = 0
let refreshRequestController: AbortController | null = null
let refreshRequestId = 0
let operationController = new AbortController()
let openingDeadline: ReturnType<typeof setTimeout> | undefined
const OPEN_TIMEOUT_MS = 180_000
const IMAGE_PREPARATION_TIMEOUT_MS = 720_000
let openingStartedAt = 0
let openingDeadlineAt = 0
const activeWorkspace = computed(() => workspaces.value.find(item => item.state !== 'deleted') || null)
const storageRecovery = computed(() => {
  const w = activeWorkspace.value
  return w?.storage_recovery_mode === true || (!!w && ['stopped', 'dormant', 'starting'].includes(w.state)
    && w.storage_status === 'over_limit' && typeof w.storage_logical_bytes === 'number'
    && typeof w.desired_disk_bytes === 'number' && w.storage_logical_bytes >= w.desired_disk_bytes)
})
const storageRecoveryVerification = computed(() => {
  const w = activeWorkspace.value
  return w?.storage_recovery_mode === true && w.storage_status !== 'over_limit'
    && typeof w.storage_logical_bytes === 'number' && typeof w.desired_disk_bytes === 'number'
    && w.storage_logical_bytes < w.desired_disk_bytes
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
  if (!placeholderUsable()) { failNavigation(); return }
  if (!repositorySelectionValid.value) { closePlaceholder(); phase.value = 'error'; errorMessage.value = t('training_workspace.editor.messages.invalidRepository'); clearDeadline(); return }
  if (!canWrite.value) {
    closePlaceholder()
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
    if (!placeholderUsable()) { failNavigation(); return }
    if (stoppingId) {
      if (result.workspace?.id !== stoppingId || ['stopped', 'dormant'].includes(result.workspace.state)) {
        resetOpening()
        return
      }
      if (result.workspace.state !== 'stopping') {
        if (['running', 'idle'].includes(result.workspace.state)) {
          const history = await apiCall<{ items?: Array<{ workspace_id: string; kind: string; state: string; error_code: string }> }>(
            client => client.get(`${workspaceEndpoints.operations(props.projectId, stoppingId)}?limit=1`, { signal: controller.signal }), true,
          )
          if (destroyed || requestId !== refreshRequestId) return
          const latest = history.items?.[0]
          if (latest?.workspace_id === stoppingId && latest.kind === 'stop' && latest.state === 'failed' && latest.error_code === 'runtime_stop_save_blocked') {
            clearPoll()
            clearDeadline()
            closePlaceholder()
            phase.value = 'error'
            errorMessage.value = t('training_workspace.manager.result.errors.stopSaveBlocked', '工作区仍在运行。请保存所有文档后重试停止。')
            return
          }
        }
        throw new Error('stop failed')
      }
      schedulePoll()
      return
    }
    workspaces.value = result.workspace ? [result.workspace] : []
    const workspace = activeWorkspace.value
    updateImagePreparation(result)
    const capacityFailure = workspace?.state === 'failed' ? workspaceRuntimeStartFailure(result.start_failure) : null
    if (capacityFailure && !explicitlyRetryCapacity) {
      stopForRuntimeFailure(capacityFailure)
      return
    }
    explicitlyRetryCapacity = false
    if (phase.value !== 'starting') {
      await openEditor()
      return
    }
    if (!workspace && failedRecoveries === 0) {
      phase.value = 'error'
      closePlaceholder()
      errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
      clearDeadline()
      return
    }
    if (workspace?.state === 'stopped' && result.recovery_restart_required === true
        && startRequestedFor?.run === openingRun && startRequestedFor.workspaceId === workspace.id
        && workspace.version > startRequestedFor.version) {
      if (recoveryRestarted) {
        phase.value = 'error'; closePlaceholder(); clearDeadline()
        errorMessage.value = t('training_workspace.editor.messages.recoveryRetryExhausted', '存储校验已完成，但编辑环境未能恢复，请重试。')
        return
      }
      recoveryRestarted = true
      startRequestedFor = null
      recoveryVerificationStartedAt = null
      lifecyclePolling.reset()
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
  if (!placeholderUsable()) { failNavigation(); return }
  const run = openingRun
  conflict.value = null
  phase.value = 'starting'
  quotaError.value = null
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

function resetOpening(explicitRetry = false, initial = false): void {
  if (initial) {
    navigationSubmitted = false
    navigationWindow = props.embedded ? props.navigationWindow ?? null : canWrite.value ? reserveNavigationWindow() : null
  } else if (explicitRetry) {
    closePlaceholder()
    navigationSubmitted = false
    navigationWindow = reserveNavigationWindow()
  }
  stoppingId = ''
  conflict.value = null
  openingRun++; refreshRequestId++
  refreshRequestController?.abort(); operationController.abort(); operationController = new AbortController()
  clearPoll(); clearDeadline()
  ticketIssuedForRun = null; startRequestedFor = null; failedRecoveries = 0; ticketRetries = 0; workspaces.value = []
  recoveryRestarted = false; recoveryVerificationStartedAt = null
  imagePreparing.value = false; openingStartedAt = Date.now(); openingDeadlineAt = 0
  explicitlyRetryCapacity = explicitRetry
  phase.value = 'loading'; errorMessage.value = ''; quotaError.value = null; openingStep.value = 1
  showPrivacyHint.value = false
  if (!canWrite.value) { phase.value = 'no-permission'; closePlaceholder(); return }
  if (!placeholderUsable()) { failNavigation(); return }
  if (navigationWindow) renderEditorOpeningPage(navigationWindow, t('training_workspace.editor.states.loading', '正在检查你的编辑环境…'), t('training_workspace.editor.progress.status', '正在恢复或初始化编辑环境…'), document.documentElement.lang)
  watchPlaceholder()
  armDeadline()
  void refresh()
}

function armDeadline(until = openingStartedAt + OPEN_TIMEOUT_MS): void {
  clearDeadline()
  openingDeadlineAt = until
  openingDeadline = setTimeout(() => {
    openingRun++; refreshRequestId++; refreshRequestController?.abort(); operationController.abort(); clearPoll()
    closePlaceholder()
    phase.value = 'error'; errorMessage.value = imagePreparing.value
      ? t('training_workspace.editor.messages.imagePreparationWaitExpired', '镜像准备仍未完成。请稍后重新打开编辑器或联系管理员。')
      : t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
  }, Math.max(0, until - Date.now()))
}

function updateImagePreparation(result: PrivateEditorResult): void {
  const marker = result.image_preparation
  const started = typeof marker?.started_at === 'string' ? Date.parse(marker.started_at) : NaN
  const deadline = typeof marker?.deadline_at === 'string' ? Date.parse(marker.deadline_at) : NaN
  const now = Date.now()
  const pending = result.workspace?.state === 'starting' && Number.isFinite(started) && Number.isFinite(deadline)
    && deadline - started === IMAGE_PREPARATION_TIMEOUT_MS && started <= now + 30_000 && deadline > now
  if (!pending) { imagePreparing.value = false; return }
  if (!imagePreparing.value && navigationWindow && placeholderUsable()) {
    renderEditorOpeningPage(navigationWindow, t('training_workspace.editor.progress.imagePreparationTitle', '正在准备运行镜像'), t('training_workspace.editor.progress.imagePreparationText', '首次拉取可能需要几分钟，镜像就绪后才会分配运行资源。'), document.documentElement.lang)
  }
  imagePreparing.value = true
  const bounded = Math.min(deadline, openingStartedAt + IMAGE_PREPARATION_TIMEOUT_MS)
  if (bounded > openingDeadlineAt) armDeadline(bounded)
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
  const capacityFailure = workspaceRuntimeStartError(error)
  if (capacityFailure) {
    stopForRuntimeFailure(capacityFailure)
    return
  }
  quotaError.value = workspaceStorageQuotaError(error)
  errorMessage.value = quotaError.value ? storageQuotaMessage(quotaError.value) : editorErrorMessage(error)
  if (!conflict.value) closePlaceholder()
  clearDeadline()
}

function formatGiB(bytes: number): string {
  const gib = bytes / 1024 ** 3
  return gib > 0 && gib < 0.01 ? '< 0.01' : new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(gib)
}

function storageQuotaMessage(quota: WorkspaceStorageQuotaError): string {
  const heading = quota.code === 'training_workspace.storage_quota_unconfigured'
    ? t('training_workspace.editor.messages.storageQuotaUnconfigured', '存储额度尚未配置。')
    : quota.scope === 'user'
    ? t('training_workspace.editor.messages.userStorageQuotaExceeded', '用户存储额度不足。')
    : quota.scope === 'project'
      ? t('training_workspace.editor.messages.projectStorageQuotaExceeded', '项目存储额度不足。')
      : t('training_workspace.editor.messages.storageQuotaExceeded', '存储额度不足。')
  const amounts: string[] = []
  if (quota.requestedBytes !== undefined) amounts.push(t('training_workspace.editor.messages.storageQuotaRequested', '本次申请：{amount} GiB。', { amount: formatGiB(quota.requestedBytes) }))
  if (quota.remainingBytes !== undefined) amounts.push(t('training_workspace.editor.messages.storageQuotaRemaining', '当前剩余：{amount} GiB。', { amount: formatGiB(quota.remainingBytes) }))
  const guidance = hasPermission('plugin.manage')
    ? t('training_workspace.editor.messages.storageQuotaManage', '请检查存储额度，调整后重试。')
    : t('training_workspace.editor.messages.storageQuotaContact', '请联系管理员调整存储额度后重试。')
  return [heading, ...amounts, guidance].join(' ')
}

function stopForRuntimeFailure(failure: WorkspaceRuntimeStartFailure): void {
  clearPoll()
  clearDeadline()
  explicitlyRetryCapacity = false
  closePlaceholder()
  phase.value = 'error'
  quotaError.value = null
  const messages = {
    runtime_pool_capacity_unavailable: ['runtimeCapacityUnavailable', '编辑环境资源暂时不足。'],
    runtime_pool_missing: ['runtimePoolMissing', '当前工作区配置的编辑运行环境已不存在。'],
    runtime_pool_down: ['runtimePoolDown', '当前编辑运行环境不可用。'],
    runtime_pool_draining: ['runtimePoolDraining', '当前编辑运行环境正在维护排空，暂不接受新的会话。'],
    runtime_pool_placement_unavailable: ['runtimePlacementUnavailable', '暂无符合当前编辑环境要求的可用节点。'],
  } as const
  const [headingKey, headingFallback] = messages[failure.code]
  const heading = t(`training_workspace.editor.messages.${headingKey}`, headingFallback)
  const rows: string[] = []
  const formatCores = (n: number) => new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 }).format(n / 1000)
  const specs = [
    { dimension: 'cpu', key: 'cpu_millicores', format: formatCores, label: 'runtimeCapacityCpu', fallback: 'CPU（核）' },
    { dimension: 'memory', key: 'memory_bytes', format: formatGiB, label: 'runtimeCapacityMemory', fallback: '内存（GiB）' },
    { dimension: 'disk', key: 'disk_bytes', format: formatGiB, label: 'runtimeCapacityDisk', fallback: '存储空间（GiB）' },
  ] as const
  for (const { dimension, key, format, label, fallback } of specs) {
    if (!failure.dimensions.includes(dimension)) continue
    const resource = t(`training_workspace.editor.messages.${label}`, fallback)
    const requested = failure.requested[key]
    const available = failure.available[key]
    if (requested !== undefined && available !== undefined) {
      rows.push(t('training_workspace.editor.messages.runtimeCapacityPair', '{resource}：本次需要 {requested}，当前可用 {available}。', { resource, requested: format(requested), available: format(available) }))
    } else if (requested !== undefined) {
      rows.push(t('training_workspace.editor.messages.runtimeCapacityRequest', '{resource}：本次需要 {requested}，可用容量不足。', { resource, requested: format(requested) }))
    } else {
      rows.push(t('training_workspace.editor.messages.runtimeCapacityDimension', '{resource}可用容量不足。', { resource }))
    }
  }
  for (const dimension of ['running_slots', 'starting_slots'] as const) {
    if (!failure.dimensions.includes(dimension)) continue
    const resource = t(`training_workspace.editor.messages.${dimension === 'running_slots' ? 'runtimeCapacityRunning' : 'runtimeCapacityStarting'}`, dimension === 'running_slots' ? '运行名额' : '启动名额')
    if (failure.available[dimension] !== undefined) rows.push(t('training_workspace.editor.messages.runtimeCapacitySlots', '{resource}：当前可用 {available}。', { resource, available: failure.available[dimension]! }))
    else rows.push(t('training_workspace.editor.messages.runtimeCapacityDimension', '{resource}可用容量不足。', { resource }))
  }
  const temporary = failure.code === 'runtime_pool_capacity_unavailable' || failure.code === 'runtime_pool_draining'
  const guidance = temporary
    ? t('training_workspace.editor.messages.runtimeCapacityRetry', '请等待资源释放或维护完成后手动重试。')
    : failure.code === 'runtime_pool_placement_unavailable'
      ? t('training_workspace.editor.messages.runtimePlacementRetry', '请稍后手动重试，若仍不可用请联系管理员。')
      : t('training_workspace.editor.messages.runtimeCapacityContact', '请联系管理员检查运行环境配置后重试。')
  errorMessage.value = [heading, ...rows, guidance].join('\n')
}

function postStartFailure(run: number, result: PrivateEditorResult): boolean {
  if (!isCurrentRun(run) || result.workspace?.state !== 'failed') return false
  const failure = workspaceRuntimeStartFailure(result.start_failure)
  if (!failure) return false
  stopForRuntimeFailure(failure)
  return true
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
  if (!placeholderUsable()) { failNavigation(); return }
  if (!canWrite.value) {
    closePlaceholder()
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
      if (!placeholderUsable()) { failNavigation(); return }
      openingStep.value = 2
      workspaces.value = result.workspace ? [result.workspace] : []
      if (postStartFailure(run, result)) return
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
    } catch (error: unknown) {
      showOpeningError(run, error)
    }
    return
  }
  if (['running', 'idle'].includes(workspace.state)) {
    // With usage below the new cap, give the server one bounded interval to
    // complete its recovery measurement and system stop. Actual over-limit
    // sessions must still open promptly for the user's file recovery.
    if (workspace.storage_recovery_mode === true && storageRecoveryVerification.value) {
      recoveryVerificationStartedAt ??= Date.now()
      startRequestedFor ??= { run, workspaceId: workspace.id, version: workspace.version }
      if (Date.now() - recoveryVerificationStartedAt < 45_000) {
        phase.value = 'starting'; openingStep.value = 2; showPrivacyHint.value = false
        schedulePoll()
        return
      }
    }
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
    startRequestedFor = { run, workspaceId: workspace.id, version: workspace.version }
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest(), { signal: operationController.signal }),
        true,
      )
      if (!isCurrentRun(run)) return
      workspaces.value = result.workspace ? [result.workspace] : []
      if (postStartFailure(run, result)) return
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
      closePlaceholder()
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
      if (postStartFailure(run, result)) return
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
    } catch (error) {
      showOpeningError(run, error)
    }
    return
  }
  phase.value = 'starting'
  openingStep.value = imagePreparing.value ? 1 : 2
  showPrivacyHint.value = false
  schedulePoll()
}

async function issueIdeTicket(run: number, workspace: Workspace): Promise<void> {
  if (!isCurrentRun(run) || ticketIssuedForRun === run) return
  if (!placeholderUsable()) { failNavigation(); return }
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
    if (!placeholderUsable()) { failNavigation(); return }
    openingStep.value = 4
    await exchangeWorkspaceSession(workspace.id, ticket, navigationWindow!.document)
    navigationSubmitted = true
    stopNavigationWatch()
    navigationWindow = null
    clearDeadline()
    if (props.embedded) emit('close')
    else phase.value = 'opened'
  } catch (error: unknown) {
    if (!isCurrentRun(run)) return
    ticketIssuedForRun = null
    const status = workspaceErrorStatus(error)
    if (!workspaceStorageQuotaError(error) && !workspaceRuntimeStartError(error) && openingStep.value === 3 && status !== null && [409, 500, 502, 503, 504].includes(status) && ticketRetries < 9) {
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
  explicitlyRetryCapacity = false
  clearPoll()
  phase.value = 'error'
  quotaError.value = null
  errorMessage.value = t('training_workspace.editor.messages.cancelled', '已取消打开编辑器')
  showPrivacyHint.value = false
  closePlaceholder()
  if (props.embedded) emit('close')
}

onMounted(() => resetOpening(false, true))
watch(() => [props.projectId, repositoryId.value, canWrite.value] as const, () => resetOpening(false), { flush: 'sync' })
onUnmounted(() => {
  destroyed = true
  closePlaceholder()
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

    <v-card v-else-if="phase === 'opened'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-icon icon="mdi-open-in-new" size="32" />
        <p>{{ t('training_workspace.editor.states.openedInNewTab', '编辑器已在新标签页打开。') }}</p>
        <v-btn @click="resetOpening(true)">{{ t('training_workspace.editor.actions.retry', '重试') }}</v-btn>
      </v-card-text>
    </v-card>

    <v-card v-else-if="phase === 'error'" variant="outlined" class="workspace-editor-entry__card">
      <v-card-text class="workspace-editor-entry__state">
        <v-icon icon="mdi-alert-circle-outline" size="42" color="error" />
        <h2 class="text-subtitle-1">{{ t('training_workspace.editor.states.errorTitle', '暂时无法打开编辑环境') }}</h2>
        <p class="text-body-2 text-medium-emphasis" role="alert">{{ errorMessage }}</p>
        <v-btn v-if="quotaSettings" href="/plugins/training-core/pools/users" target="_blank" rel="noopener noreferrer" variant="outlined">{{ t('training_workspace.editor.actions.quotaSettings', '查看用户额度') }}</v-btn>
        <v-btn color="primary" prepend-icon="mdi-refresh" @click="resetOpening(true)">{{ t('training_workspace.editor.actions.retry', '重试') }}</v-btn>
      </v-card-text>
    </v-card>

  </v-container>
  <EditorOpenProgressDialog
      :switching="!!conflict"
      @switch-workspace="switchWorkspace"
      :model-value="!!conflict || embedded || phase === 'starting'"
      :error-message="(conflict || embedded) && ['error', 'no-permission'].includes(phase) ? errorMessage : ''"
      :can-retry="phase !== 'no-permission'"
      :quota-settings="quotaSettings"
      @retry="resetOpening(true)"
      :step="openingStep"
      :show-privacy-hint="showPrivacyHint"
      :storage-recovery="storageRecovery"
      :storage-recovery-verification="storageRecoveryVerification"
      :image-preparing="imagePreparing"
      @update:model-value="value => { if (!value) cancelOpening() }"
      @cancel="cancelOpening"
    />
</template>

<style scoped>
.workspace-editor-entry__state { display: grid; justify-items: center; gap: 12px; padding: 32px; text-align: center; }
</style>
