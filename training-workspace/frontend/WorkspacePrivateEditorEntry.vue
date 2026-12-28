<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, inject, onMounted, onUnmounted, shallowRef, watch } from 'vue'
import { routeLocationKey } from 'vue-router'
import WorkspaceRunningLimit from "./components/WorkspaceRunningLimit.vue"
import EditorOpenProgressDialog from './components/EditorOpenProgressDialog.vue'
import { exchangeWorkspaceSession, type WorkspaceIdeTicket } from './composables/workspaceSession.ts'
import { useWorkspaceApi, workspaceErrorMessage, workspaceErrorStatus, workspaceErrorCode, workspaceStorageQuotaError, workspaceRuntimeStartFailure, workspaceRuntimeStartError, type WorkspaceStorageQuotaError, type WorkspaceRuntimeStartFailure } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'
import { useWorkspacePolling } from './composables/useWorkspacePolling.ts'
import { closeEditorPreparationTab, isEditorPreparationTab, reserveEditorPreparationTab, renderEditorOpeningPage, waitForEditorNavigation } from './composables/editorOpeningPage.ts'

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

const props = defineProps<{ projectId: string; repositoryId?: string; embedded?: boolean; takeEditorTab?: () => Window | null }>()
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
const phase = shallowRef<'loading' | 'starting' | 'no-permission' | 'error' | 'ready' | 'opened'>('loading')
const workspaces = shallowRef<Workspace[]>([])
const conflict = shallowRef<Workspace | null>(null)
let stoppingId = ''
const errorMessage = shallowRef('')
const quotaError = shallowRef<WorkspaceStorageQuotaError | null>(null)
const runningLimit = shallowRef(false)
const quotaSettings = computed(() => phase.value === 'error' && !!quotaError.value && hasPermission('plugin.manage'))
const openingStep = shallowRef<1 | 2 | 3 | 4>(1)
const showPrivacyHint = shallowRef(false)
const imagePreparing = shallowRef(false)
let openingRun = 0
let ticketIssuedForRun: number | null = null
let readyTicket: { workspaceId: string; value: WorkspaceIdeTicket } | null = null
let navigationWindow: Window | null = null
let navigationSubmitted = false
let navigationRun: number | null = null
let fallbackToCurrentDocument = false
let requiresFreshTicket = false

function closePlaceholder(): void {
  if (!navigationSubmitted) closeEditorPreparationTab(navigationWindow)
  navigationWindow = null
  readyTicket = null
}
// A blocked popup (null) may use the ready dialog. Closing an existing
// reservation explicitly cancels opening; never mint a ticket in that case.
// A repurposed tab is left alone and may use the manual ready action.
function cancelIfReservationClosed(): boolean {
  if (!navigationWindow || !navigationWindow.closed) return false
  cancelOpening()
  return true
}

function reserveNavigationWindow(): Window | null {
  return reserveEditorPreparationTab(t('training_workspace.editor.progress.title', '正在打开编辑器'), t('training_workspace.editor.progress.reservedHint', '工作区正在原页面准备，就绪后将自动打开编辑器。'))
}
// 启动锁按 (run, workspace) 作用域：同一 run 内会话可能经历
// failed→删除→重建，新会话必须能独立提交一次启动；仅当同一 run 针对
// 同一会话重复进入 stopped 分支时去重，避免轮询期间重复提交
let startRequestedFor: { run: number; workspaceId: string; version: number } | null = null
// 自动恢复与单次竞态重试始终绑定本轮、同一会话和服务端确认的版本。
let recoveryRestart: { run: number; workspaceId: string; version: number; retried: boolean; retry: { error: unknown } | null } | null = null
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
let primaryReadFailures = 0
let verifiedRecoveryId: string | null = null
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
  // Only this explicitly initiated UI can poll faster; cold image pulls and transient failures retain backoff.
  maxDelayMs: () => imagePreparing.value || stoppingId || primaryReadFailures > 0 ? 15_000
    : (verifiedRecoveryId !== null && activeWorkspace.value?.id === verifiedRecoveryId) || recoveryRestart || Date.now() - openingStartedAt < 20_000 ? 3_000 : 15_000,
  runWhenHidden: true,
  onInactive: () => refreshRequestController?.abort(),
})

async function refresh(): Promise<void> {
  if (destroyed || cancelIfReservationClosed()) return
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
  let primaryReadCompleted = false
  try {
    const result = await apiCall<PrivateEditorResult>(
      client => client.get(workspaceEndpoints.privateEditor(props.projectId, stoppingId ? undefined : selectedRepository()), { signal: controller.signal }),
      true,
    )
    primaryReadCompleted = true
    primaryReadFailures = 0
    if (destroyed || requestId !== refreshRequestId || cancelIfReservationClosed()) return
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
    if (storageRecoveryVerification.value && workspace) verifiedRecoveryId = workspace.id
    else if (!workspace || workspace.id !== verifiedRecoveryId) verifiedRecoveryId = null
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
    const retry = recoveryRestart
    if (retry?.retry) {
      // 409 可能是计量台账/乐观版本竞态。只在新读到的原会话仍有同一系统停止
      // 确认时再次提交；用户手动停止、切换会话、版本倒退或其他状态不得自动启动。
      const sameRun = workspace !== null && retry.run === openingRun && workspace.id === retry.workspaceId
        && workspace.storage_recovery_mode === false && Number.isSafeInteger(workspace.version)
        && workspace.version >= retry.version && Date.now() < openingDeadlineAt
      const alreadyStarting = sameRun && workspace.version > retry.version
        && ['starting', 'running', 'idle'].includes(workspace.state) && result.recovery_restart_required !== true
      if (alreadyStarting) {
        // Another guarded request won the CAS; observe the exact same session, never resend a start.
        retry.retry = null
        retry.version = workspace.version
      } else {
        if (!sameRun || workspace.state !== 'stopped' || result.recovery_restart_required !== true) {
          await showOpeningError(openingRun, retry.retry.error)
          return
        }
        retry.retry = null
        retry.version = workspace.version
        startRequestedFor = null
      }
    }
    if (!workspace && failedRecoveries === 0) {
      phase.value = 'error'
      closePlaceholder()
      errorMessage.value = t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。')
      clearDeadline()
      return
    }
    if (workspace?.state === 'stopped' && result.recovery_restart_required === true
        && workspace.storage_recovery_mode === false
        && startRequestedFor?.run === openingRun && startRequestedFor.workspaceId === workspace.id
        && Number.isSafeInteger(workspace.version) && workspace.version > startRequestedFor.version) {
      if (recoveryRestart) {
        phase.value = 'error'; closePlaceholder(); clearDeadline()
        errorMessage.value = t('training_workspace.editor.messages.recoveryRetryExhausted', '存储校验已完成，但编辑环境未能恢复，请重试。')
        return
      }
      recoveryRestart = { run: openingRun, workspaceId: workspace.id, version: workspace.version, retried: false, retry: null }
      startRequestedFor = null
      lifecyclePolling.reset()
    }
    await continueOpening(openingRun, workspace)
  } catch (error: unknown) {
    if (destroyed || controller.signal.aborted || requestId !== refreshRequestId) return
    if (!primaryReadCompleted && retryPrimaryRead(error)) return
    await showOpeningError(openingRun, error)
  } finally {
    if (refreshRequestController === controller) refreshRequestController = null
  }
}

function retryPrimaryRead(error: unknown): boolean {
  if (primaryReadFailures >= 3 || stoppingId || phase.value !== 'starting') return false
  if (workspaceErrorCode(error) && workspaceErrorStatus(error) !== 429) return false
  const status = workspaceErrorStatus(error)
  const detail = error as { code?: unknown; isAxiosError?: unknown; response?: { headers?: Record<string, unknown> } } | null
  const explicitNetworkFailure = status === null && detail?.isAxiosError === true
    && ['ERR_NETWORK', 'ECONNABORTED', 'ETIMEDOUT'].includes(String(detail.code))
  if (!explicitNetworkFailure && ![408, 429, 502, 503, 504].includes(status ?? 0)) return false
  const headers = detail?.response?.headers
  const raw = headers?.['retry-after'] ?? headers?.['Retry-After']
  const retryAfter = typeof raw === 'string' || typeof raw === 'number' ? String(raw) : ''
  const serverDelay = /^\d+$/.test(retryAfter) ? Number(retryAfter) * 1000
    : retryAfter ? Math.max(0, Date.parse(retryAfter) - Date.now()) : 0
  const minimum = Math.max(2_000 * (2 ** primaryReadFailures), Number.isFinite(serverDelay) ? serverDelay : 0)
  if (!Number.isFinite(minimum) || Date.now() + minimum >= openingDeadlineAt) return false
  primaryReadFailures++
  waitingForWorkspace = true
  lifecyclePolling.schedule(true, minimum)
  return true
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

function resetOpening(explicitRetry = false, reserved: Window | null = null): void {
  closePlaceholder()
  navigationWindow = reserved
  navigationSubmitted = false
  navigationRun = null
  fallbackToCurrentDocument = false
  requiresFreshTicket = false
  stoppingId = ''
  conflict.value = null
  openingRun++; refreshRequestId++
  refreshRequestController?.abort(); operationController.abort(); operationController = new AbortController()
  clearPoll(); clearDeadline()
  ticketIssuedForRun = null; startRequestedFor = null; failedRecoveries = 0; ticketRetries = 0; workspaces.value = []
  recoveryRestart = null
  primaryReadFailures = 0
  verifiedRecoveryId = null
  lifecyclePolling.reset()
  imagePreparing.value = false; openingStartedAt = Date.now(); openingDeadlineAt = 0
  explicitlyRetryCapacity = explicitRetry
  phase.value = 'loading'; errorMessage.value = ''; quotaError.value = null; runningLimit.value = false; openingStep.value = 1
  showPrivacyHint.value = false
  if (!canWrite.value) { phase.value = 'no-permission'; closePlaceholder(); return }
  if (cancelIfReservationClosed()) return
  if (explicitRetry && !navigationWindow && navigator.userActivation?.isActive) navigationWindow = reserveNavigationWindow()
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
      : storageRecoveryVerification.value
        ? t('training_workspace.editor.messages.recoveryVerificationTimeout', '存储校验尚未完成，原文件已保留，请稍后重试。')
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
  recoveryRestart = null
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
  runningLimit.value = workspaceErrorCode(error) === 'training_workspace.running_limit_reached'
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
  if (quota.requestedBytes !== undefined) amounts.push(t('training_workspace.editor.messages.storageQuotaRequested', '工作区容量上限：{amount} GiB。', { amount: formatGiB(quota.requestedBytes) }))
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
  if (workspaceErrorCode(error) === 'training_workspace.running_limit_reached' || message === 'running workspace limit reached') {
    return t('training_workspace.editor.messages.runningWorkspaceLimit', '运行中的工作区已达到上限。请结束另一个工作区后重试。')
  }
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
  if (!isCurrentRun(run) || cancelIfReservationClosed()) return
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
      openingStep.value = 2
      workspaces.value = result.workspace ? [result.workspace] : []
      updateImagePreparation(result)
      if (postStartFailure(run, result)) return
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
    } catch (error: unknown) {
      showOpeningError(run, error)
    }
    return
  }
  if (['running', 'idle'].includes(workspace.state)) {
    // Do not issue a ticket for a verification-only runtime that the server
    // is about to stop. Wait within the existing overall opening deadline;
    // actual over-limit sessions may still open for explicit file recovery.
    if (workspace.storage_recovery_mode === true && storageRecoveryVerification.value) {
      startRequestedFor ??= { run, workspaceId: workspace.id, version: workspace.version }
      phase.value = 'starting'; openingStep.value = 2; showPrivacyHint.value = false
      schedulePoll()
      return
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
    const resume = recoveryRestart
    if (resume && (resume.run !== run || resume.workspaceId !== workspace.id || resume.version !== workspace.version
        || workspace.state !== 'stopped' || workspace.storage_recovery_mode !== false || Date.now() >= openingDeadlineAt)) {
      await showOpeningError(run, new Error('workspace recovery restart is stale'))
      return
    }
    startRequestedFor = { run, workspaceId: workspace.id, version: workspace.version }
    const request = { ...editorRequest(), ...(resume ? { resume_workspace_id: resume.workspaceId, expected_version: resume.version } : {}) }
    try {
      const result = await apiCall<PrivateEditorResult>(
        client => client.post(workspaceEndpoints.privateEditor(props.projectId), request, { signal: operationController.signal }),
        true,
      )
      if (!isCurrentRun(run)) return
      if (resume && result.workspace?.id !== resume.workspaceId) {
        await showOpeningError(run, new Error('workspace recovery start response differs'))
        return
      }
      workspaces.value = result.workspace ? [result.workspace] : []
      updateImagePreparation(result)
      if (postStartFailure(run, result)) return
      if (result.workspace) await continueOpening(run, result.workspace)
      else schedulePoll()
    } catch (error: unknown) {
      if (!isCurrentRun(run)) return
      startRequestedFor = null
      const message = workspaceErrorMessage(error)
      const explicitConflict = ['training_workspace.repository_mismatch', 'running workspace limit reached',
        'default runtime pool is not configured or unavailable', 'storage backend does not support an enforceable capacity change'].includes(message)
      if (resume && !resume.retried && !explicitConflict && workspaceErrorStatus(error) === 409
          && workspaceErrorCode(error) === 'training_workspace.conflict' && Date.now() < openingDeadlineAt) {
        resume.retried = true
        resume.retry = { error }
        lifecyclePolling.reset()
        schedulePoll()
        return
      }
      await showOpeningError(run, error)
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
      updateImagePreparation(result)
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

async function issueIdeTicket(run: number, workspace: Workspace, navigateInLauncher = false): Promise<void> {
  if (!isCurrentRun(run) || ticketIssuedForRun === run || cancelIfReservationClosed()) return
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
    if (!isCurrentRun(run) || cancelIfReservationClosed()) return
    openingStep.value = 4
    clearDeadline()
    readyTicket = { workspaceId: workspace.id, value: ticket }
    requiresFreshTicket = false
    phase.value = 'ready'
    // Navigate the reserved tab only after runtime and ticket readiness. If the
    // initiating gesture could not reserve a tab, keep a single explicit open action.
    await openReadyEditor(false, navigateInLauncher)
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

async function openReadyEditor(refreshExpired = true, navigateInLauncher = false): Promise<void> {
  if (phase.value !== 'ready' || !readyTicket || navigationRun === openingRun || !canWrite.value) return
  const run = openingRun
  const pending = readyTicket
  // The standalone page is already the dedicated editor launcher. Its
  // explicit ready action can navigate here if automatic window creation
  // was unavailable; the embedded project keeps the normal new-tab flow.
  let navigateHere = navigateInLauncher || (refreshExpired && (!props.embedded || fallbackToCurrentDocument))
  if (cancelIfReservationClosed()) return
  if (!navigateHere && navigationWindow && !isEditorPreparationTab(navigationWindow)) {
    navigationWindow = null
    if (!refreshExpired) return
  }
  // A manual click reserves before awaiting a refreshed ticket. The original
  // automatic path does not navigate a tab the user closed or repurposed.
  if (!navigateHere && !navigationWindow && refreshExpired) {
    navigationWindow = reserveNavigationWindow()
    if (!navigationWindow) navigateHere = true
  }
  if (requiresFreshTicket || pending.value.expires_at <= Math.floor(Date.now() / 1000) + 2) {
    // Never submit an expired ticket or navigate before the new route check.
    if (!refreshExpired) return
    readyTicket = null
    ticketIssuedForRun = null
    armDeadline(Date.now() + OPEN_TIMEOUT_MS)
    const workspace = activeWorkspace.value
    if (!workspace || workspace.id !== pending.workspaceId) { await showOpeningError(run, new Error('workspace changed')); return }
    await issueIdeTicket(run, workspace, navigateHere)
    return
  }
  if (navigateHere) {
    closeEditorPreparationTab(navigationWindow)
    navigationWindow = null
    navigationRun = run
    try {
      // Keep the same scope-validated, one-time top-level form POST; never
      // place the ticket in a URL or storage, and never claim a new tab.
      await exchangeWorkspaceSession(pending.workspaceId, pending.value, document)
      if (!isCurrentRun(run)) return
      navigationSubmitted = true
      readyTicket = null
      phase.value = 'starting'
      openingStep.value = 3
      armDeadline(Date.now() + OPEN_TIMEOUT_MS)
    } catch (error) {
      await showOpeningError(run, error)
    } finally {
      if (navigationRun === run) navigationRun = null
    }
    return
  }
  if (!navigationWindow) {
    // Direct-route entry or a blocked reservation can still succeed if popups
    // are allowed. Otherwise leave the ready dialog and its single open button.
    if (refreshExpired) return
    navigationWindow = reserveNavigationWindow()
  }
  if (!isEditorPreparationTab(navigationWindow)) return
  const tab = navigationWindow
  navigationRun = run
  try {
    renderEditorOpeningPage(tab, t('training_workspace.editor.progress.frontendTitle', '正在加载编辑器…'), t('training_workspace.editor.progress.frontendText', '编辑器已就绪，正在连接会话并加载界面资源。'), document.documentElement.lang)
    const targetDocument = tab.document
    phase.value = 'starting'
    openingStep.value = 3
    await exchangeWorkspaceSession(pending.workspaceId, pending.value, targetDocument)
    const outcome = await waitForEditorNavigation(tab, operationController.signal)
    if (!isCurrentRun(run) || outcome === 'cancelled') return
    if (outcome === 'closed') { cancelOpening(); return }
    if (outcome === 'blocked') {
      // Do not reuse a possibly consumed ticket. Keep the single ready
      // action available and allow explicit navigation in the current page.
      closeEditorPreparationTab(tab)
      navigationWindow = null
      fallbackToCurrentDocument = true
      requiresFreshTicket = true
      openingStep.value = 4
      phase.value = 'ready'
      return
    }
    navigationSubmitted = true
    navigationWindow = null
    readyTicket = null
    clearDeadline()
    if (props.embedded) emit('close')
    else phase.value = 'opened'
  } catch (error) {
    await showOpeningError(run, error)
  } finally {
    if (navigationRun === run) navigationRun = null
  }
}
function cancelOpening(): void {
  if (phase.value !== 'starting' && phase.value !== 'loading' && phase.value !== 'ready' && !props.embedded && !conflict.value && !runningLimit.value) return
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
  runningLimit.value = false
  errorMessage.value = t('training_workspace.editor.messages.cancelled', '已取消打开编辑器')
  showPrivacyHint.value = false
  closePlaceholder()
  if (props.embedded) emit('close')
}

onMounted(() => resetOpening(false, canWrite.value && repositorySelectionValid.value ? props.takeEditorTab?.() ?? null : null))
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
        <StateIllustration name="no-permission" :width="164" />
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
        <StateIllustration name="error" :width="164" />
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
      :model-value="!!conflict || embedded || runningLimit || phase === 'starting' || phase === 'ready'"
      :error-message="(conflict || embedded || runningLimit) && ['error', 'no-permission'].includes(phase) ? errorMessage : ''"
      :can-retry="phase !== 'no-permission' && !runningLimit"
      :quota-settings="quotaSettings"
      @retry="resetOpening(true)"
      :step="openingStep"
      :ready="phase === 'ready'"
      :storage-stopping="!!stoppingId"
      :workspace-state="activeWorkspace?.state"
      @open-editor="openReadyEditor(true)"
      :show-privacy-hint="showPrivacyHint"
      :storage-recovery="storageRecovery"
      :storage-recovery-verification="storageRecoveryVerification"
      :image-preparing="imagePreparing"
      @update:model-value="value => { if (!value) cancelOpening() }"
      @cancel="cancelOpening"
    >
      <WorkspaceRunningLimit v-if="runningLimit" @retry="resetOpening(true)" />
    </EditorOpenProgressDialog>
</template>

<style scoped>
.workspace-editor-entry__state { display: grid; justify-items: center; gap: 12px; padding: 32px; text-align: center; }
</style>
