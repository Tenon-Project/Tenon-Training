<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, toRef, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { PluginStateView } from '@tenon/plugin-ui'
import WorkspacePolicyDialog from './components/WorkspacePolicyDialog.vue'
import type { WorkspacePolicySubmit } from './components/WorkspacePolicyDialog.vue'
import WorkspaceDiagnosticsDialog from './components/WorkspaceDiagnosticsDialog.vue'
import type { Workspace, SessionRow, Project, RuntimePool, RuntimeTemplate } from './types/workspaceSession.ts'
import WorkspaceResizeDialog from './components/WorkspaceResizeDialog.vue'
import WorkspaceSessionDetailDrawer from './components/WorkspaceSessionDetailDrawer.vue'
import WorkspaceSessionTable, { type WorkspaceSessionAction } from './components/WorkspaceSessionTable.vue'
import WorkspaceStopConfirmDialog from './components/WorkspaceStopConfirmDialog.vue'
import { useWorkspaceApi, workspaceErrorMessage, workspaceErrorStatus } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { useWorkspaceClock } from './composables/useWorkspaceClock.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'
import { useWorkspacePolling } from './composables/useWorkspacePolling.ts'
import { workspacePolicyFailureKey } from './composables/workspacePolicyFeedback.ts'
import { useWorkspaceSessionDetails } from './composables/useWorkspaceSessionDetails.ts'
import { useWorkspaceManagerNavigation, WORKSPACE_SESSION_STATES as STATE_VALUES } from './composables/useWorkspaceManagerNavigation.ts'
import { sameWorkspaceUuid } from './composables/workspaceUuid.ts'
import { useWorkspaceOperationPresentation } from './composables/useWorkspaceOperationPresentation.ts'
import { useWorkspaceSessionPresentation } from './composables/useWorkspaceSessionPresentation.ts'
import { isStoppable, canEditPolicy, canResizeWorkspace } from './composables/workspaceSessionCapabilities.ts'
import { parseWorkspaceCatalog } from './composables/workspaceSessionDetailParsers.ts'






interface OperationResult { workspace: Workspace }
interface StopIntent { workspace_version: number; token: string }
interface StopWorkspaceDetail extends SessionRow { stop_intent?: unknown }

type WorkspaceOperationKind = 'start' | 'stop' | 'delete'

interface WorkspaceOperationFailure {
  workspaceId: string
  kind: WorkspaceOperationKind
  message: string
}



const { apiCall, loading, notify, hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const { operationKindLabel } = useWorkspaceOperationPresentation()
const rows = ref<SessionRow[]>([])
const projects = ref<Project[]>([])
const runtimePools = ref<RuntimePool[]>([])
const templates = ref<RuntimeTemplate[]>([])
const navigation = useWorkspaceManagerNavigation()
const search = toRef(navigation.state, 'search')
const projectFilter = toRef(navigation.state, 'project')
const ownerFilter = toRef(navigation.state, 'owner')
const stateFilter = toRef(navigation.state, 'state')
const activityFilter = toRef(navigation.state, 'activity')
const listPage = toRef(navigation.state, 'page')
const detailUnavailable = ref('')
const operatingIds = ref(new Set<string>())
const details = useWorkspaceSessionDetails()
const { operations, traffic: trafficSummary, diagnostics: diagnosticsData, error: detailError } = details
const detailKind = computed(() => details.selected.value?.panel || 'runtime')
const detailDrawer = computed({
  get: () => Boolean(details.selected.value && details.selected.value.panel !== 'diagnostics'),
  set: (open: boolean) => { if (!open) navigation.close() },
})
const operationWorkspace = computed(() => details.selected.value?.panel === 'operations' ? details.selected.value.workspace : null)
const resizeDialog = ref(false)
const resizeWorkspace = ref<SessionRow | null>(null)
const resizing = ref(false)
const stopConfirmDialog = ref(false)
const stopConfirmWorkspace = ref<SessionRow | null>(null)
const stopConfirmIntent = ref<string | null>(null)
let stopReadSerial = 0
const stopForced = ref(false)
const deleteConfirmDialog = ref(false)
const deleteConfirmWorkspace = ref<SessionRow | null>(null)
const policyDialog = ref(false)
const policyWorkspace = ref<SessionRow | null>(null)
const policySubmitting = ref(false)
const policyError = ref('')
const diagnosticsDialog = computed({
  get: () => detailKind.value === 'diagnostics' && Boolean(details.selected.value),
  set: (open: boolean) => { if (!open) navigation.close() },
})
const diagnosticsWorkspace = computed(() => details.selected.value?.panel === 'diagnostics' ? details.selected.value.workspace : null)
const diagnosticsLoading = computed(() => details.loading.value && detailKind.value === 'diagnostics')
const diagnosticsError = computed(() => detailKind.value === 'diagnostics' ? detailError.value : '')
const loadError = ref('')
const loadForbidden = ref(false)
const operationFailure = ref<WorkspaceOperationFailure | null>(null)
const initialLoaded = ref(false)
const nowMs = useWorkspaceClock()
const presentation = useWorkspaceSessionPresentation(templates, nowMs)
const { policyName, templateName, ownerName, ownerEmail, latestActivity, formatTime, formatBytes,
  formatDuration, stateLabel, stateColor } = presentation
function handleSessionAction(action: WorkspaceSessionAction, workspace: SessionRow) {
  if (['start', 'stop', 'policy', 'resize', 'delete'].includes(action) && !canWrite.value) return
  const current = rows.value.find(row => sameWorkspaceUuid(row.id, workspace.id)) || workspace
  if ((action === 'policy' && !canEditPolicy(current)) || (action === 'resize' && !canResizeWorkspace(current))) return
  switch (action) {
    case 'diagnostics': showDiagnostics(workspace); break
    case 'start': void startWorkspace(workspace); break
    case 'stop': void stopWorkspace(workspace); break
    case 'policy': openPolicy(workspace); break
    case 'resize': openResize(workspace); break
    case 'runtime': openRuntimeStatus(workspace); break
    case 'traffic': showTraffic(workspace); break
    case 'operations': showOperations(workspace); break
    case 'delete': deleteWorkspace(workspace); break
  }
}
const { mobile, width } = useDisplay()
// The host Vuetify breakpoint marks 1024px as mobile, but the P20 reference
// keeps the admin table/filter layout until the narrow phone breakpoint.
// Keep the page-specific breakpoint explicit so tablet receives the intended
// search field, density and action affordances from the visual target.
const compactMobile = computed(() => width.value > 0 ? width.value < 768 : mobile.value)
const tablet = computed(() => width.value >= 768 && width.value < 1280)
const busy = computed(() => loading.value > 0)
const canWrite = computed(() => hasPermission('plugin.manage'))

let destroyed = false
let refreshInFlight = false
let refreshSerial = 0
const lifecyclePolling = useWorkspacePolling(() => refresh(true), {
  baseDelayMs: 1_000,
  maxDelayMs: 15_000,
})

const stateFilterItems = computed(() => [
  { value: 'all', title: t('training_workspace.manager.filter.allStates', '全部状态') },
  ...STATE_VALUES.map(state => ({ value: state, title: stateLabel(state) })),
])

const projectFilterItems = computed(() => [
  { value: 'all', title: t('training_workspace.manager.filter.allProjects', '全部项目') },
  ...projects.value.map(project => ({ value: project.id, title: project.name })),
])

const ownerFilterItems = computed(() => {
  const owners = new Map<number, string>()
  rows.value.forEach(row => owners.set(row.owner_user_id, ownerName(row)))
  return [
    { value: 'all', title: t('training_workspace.manager.filter.allUsers', '全部用户') },
    ...Array.from(owners.entries())
      .sort((left, right) => left[1].localeCompare(right[1]))
      .map(([value, title]) => ({ value: String(value), title })),
  ]
})

const activityFilterItems = computed(() => [
  { value: 'all', title: t('training_workspace.manager.filter.allActivity', '全部活动') },
  { value: '7d', title: t('training_workspace.manager.filter.activity7d', '过去 7 天') },
  { value: '30d', title: t('training_workspace.manager.filter.activity30d', '过去 30 天') },
])

const filteredRows = computed(() => rows.value.filter((row) => {
  if (projectFilter.value !== 'all' && !sameWorkspaceUuid(row.project_id, projectFilter.value)) return false
  if (ownerFilter.value !== 'all' && String(row.owner_user_id) !== ownerFilter.value) return false
  if (stateFilter.value !== 'all' && row.state !== stateFilter.value) return false
  if (activityFilter.value !== 'all') {
    const days = activityFilter.value === '7d' ? 7 : 30
    const activity = Date.parse(latestActivity(row))
    if (!Number.isFinite(activity) || nowMs.value - activity > days * 86_400_000) return false
  }
  const query = search.value.trim().toLocaleLowerCase()
  if (!query) return true
  return [
    ownerName(row), ownerEmail(row), row.project_name, row.name, row.id,
  ].some(value => value.toLocaleLowerCase().includes(query))
}))


const itemsPerPage = computed(() => navigation.state.pageSize || (compactMobile.value ? 10 : tablet.value ? 15 : 10))

function updatePageSize(value: number) {
  if (![10, 15, 20].includes(value)) return
  navigation.state.pageSize = value
  listPage.value = 1
}

watch([projectFilter, ownerFilter, stateFilter, activityFilter, search], () => {
  if (initialLoaded.value) listPage.value = 1
}, { flush: 'sync' })

watch([initialLoaded, filteredRows, itemsPerPage], () => {
  if (initialLoaded.value) navigation.reconcile(projects.value.map(item => item.id), ownerFilterItems.value.map(item => item.value), filteredRows.value.length, itemsPerPage.value)
}, { flush: 'post' })

watch([() => navigation.state.workspace, () => navigation.state.panel, initialLoaded, rows, loadError], () => {
  if (!initialLoaded.value) return
  const panel = navigation.state.panel
  const workspaceId = navigation.state.workspace
  detailUnavailable.value = ''
  if (loadError.value) { details.close(); return }
  if (!panel || !workspaceId) { details.close(); return }
  const workspace = rows.value.find(item => sameWorkspaceUuid(item.id, workspaceId))
  if (!workspace) {
    details.close()
    detailUnavailable.value = t('training_workspace.policy.errors.notFound', '会话不存在或已被移除，请刷新列表。')
    return
  }
  if (details.selected.value?.panel === panel && sameWorkspaceUuid(details.selected.value.workspace.id, workspace.id)) {
    details.selected.value = { panel, workspace }
    return
  }
  void details.open(panel, workspace)
}, { flush: 'post' })

function operationPayload(workspace: Workspace, kind: string, stopIntent?: string) {
  const operationId = crypto.randomUUID()
  return {
    expected_version: workspace.version,
    operation_id: operationId,
    idempotency_key: `workspace-${kind}:${workspace.id}:${workspace.version}:${operationId}`,
    ...(kind === 'stop' && stopIntent ? { stop_intent: stopIntent } : {}),
  }
}

async function refresh(silent = false, supersede = false) {
  if (destroyed || (refreshInFlight && !supersede)) return
  const serial = ++refreshSerial
  refreshInFlight = true
  try {
    const catalog = parseWorkspaceCatalog(await apiCall<unknown>(
      client => client.get(workspaceEndpoints.adminWorkspaces()),
      true,
    ))
    if (serial !== refreshSerial || destroyed) return
    projects.value = catalog.projects || []
    if (projectFilter.value !== 'all' && !projects.value.some(project => sameWorkspaceUuid(project.id, projectFilter.value))) {
      projectFilter.value = 'all'
    }
    templates.value = catalog.templates || []
    runtimePools.value = catalog.runtime_pools || []
    const poolNames = new Map(runtimePools.value.map(pool => [pool.id, pool.name]))
    rows.value = (catalog.items || []).map(workspace => ({
      ...workspace,
      runtime_pool_name: workspace.runtime_pool_name || poolNames.get(workspace.runtime_pool_id) || '',
    }))
    loadError.value = ''
    loadForbidden.value = false
    consumeStopDeepLink()
    if (detailDrawer.value && detailKind.value === 'operations' && operationWorkspace.value) {
      await details.refresh()
    }
  } catch (error) {
    if (serial !== refreshSerial || destroyed) return
    loadForbidden.value = workspaceErrorStatus(error) === 403
    if (loadForbidden.value) rows.value = []
    loadError.value = loadForbidden.value
      ? t('training_workspace.manager.loadForbidden', '没有查看这些编辑会话的权限。')
      : t('training_workspace.manager.loadError', '无法加载编辑会话，请重试')
    if (!silent) notify(loadError.value, 'error')
  } finally {
    if (serial === refreshSerial && !destroyed) {
      refreshInFlight = false
      initialLoaded.value = true
      scheduleRefresh()
    }
  }
}

function scheduleRefresh() {
  const transitional = rows.value.some(item => ['pending', 'provisioning', 'queued', 'starting', 'stopping'].includes(item.state)) ||
    operations.value.some(item => ['pending', 'running'].includes(item.state))
  lifecyclePolling.schedule(!destroyed && transitional)
}

async function runOperation(workspace: SessionRow, kind: WorkspaceOperationKind, stopIntent?: string) {
  if (destroyed || !canWrite.value || operatingIds.value.has(workspace.id)) return
  operationFailure.value = null
  operatingIds.value = new Set([...operatingIds.value, workspace.id])
  const endpoint = kind === 'start'
    ? workspaceEndpoints.start(workspace.project_id, workspace.id)
    : kind === 'stop'
      ? workspaceEndpoints.stop(workspace.project_id, workspace.id)
      : workspaceEndpoints.deleteWorkspace(workspace.project_id, workspace.id)
  try {
    await apiCall<OperationResult>(client => client.post(endpoint, operationPayload(workspace, kind, stopIntent)))
    const notificationKey = kind === 'start' ? 'startSubmitted' : kind === 'stop' ? 'stopSubmitted' : 'reclaimSubmitted'
    const notificationFallback = kind === 'start' ? '启动请求已提交' : kind === 'stop' ? '停止请求已提交' : '回收请求已提交'
    notify(t(`training_workspace.manager.notifications.${notificationKey}`, notificationFallback), 'success')
    await refresh(true, true)
  } catch (error) {
    let message = workspaceErrorMessage(
      error,
      t('training_workspace.manager.operationFailed', '操作{operation}失败，请检查会话状态后重试。', {
        operation: operationKindLabel(kind),
      }),
    )
    if (kind === 'stop' && workspaceErrorStatus(error) === 409) {
      const response = error && typeof error === 'object' && 'response' in error ? error.response : null
      const data = response && typeof response === 'object' && 'data' in response ? response.data : null
      const code = data && typeof data === 'object' && 'code' in data ? data.code : null
      if (code === 'training_workspace.stop_intent_stale' || message === 'workspace version differs') {
        message = t('training_workspace.manager.notifications.stopIntentChanged', '工作区状态已更新，请重新确认停止。')
      }
    }
    operationFailure.value = { workspaceId: workspace.id, kind, message }
  } finally {
    const next = new Set(operatingIds.value)
    next.delete(workspace.id)
    operatingIds.value = next
  }
}

async function retryFailedOperation() {
  const failure = operationFailure.value
  if (!failure) return
  await refresh(true, true)
  if (loadError.value) return
  const currentWorkspace = rows.value.find(item => item.id === failure.workspaceId)
  if (!currentWorkspace) {
    operationFailure.value = null
    return
  }
  if (failure.kind === 'stop') {
    await stopWorkspace(currentWorkspace)
    return
  }
  await runOperation(currentWorkspace, failure.kind)
}

async function startWorkspace(workspace: SessionRow) {
  await runOperation(workspace, 'start')
}

function isStopForced(workspace: Workspace): boolean {
  const maxRun = workspace.max_run_deadline
  if (!maxRun) return false
  const parsed = Date.parse(maxRun)
  return Number.isFinite(parsed) && parsed <= nowMs.value
}

function parseStopIntent(value: unknown, version: number): StopIntent | null {
  if (!value || typeof value !== 'object' || !('workspace_version' in value) || !('token' in value)) return null
  if (value.workspace_version !== version || typeof value.token !== 'string'
      || value.token.length < 32 || value.token.length > 256 || !/^[A-Za-z0-9_-]+$/.test(value.token)) return null
  return { workspace_version: version, token: value.token }
}

async function stopWorkspace(workspace: SessionRow) {
  if (destroyed || !canWrite.value || operatingIds.value.has(workspace.id)) return
  const serial = ++stopReadSerial
  stopConfirmDialog.value = false
  stopConfirmWorkspace.value = null
  stopConfirmIntent.value = null
  operationFailure.value = null
  operatingIds.value = new Set([...operatingIds.value, workspace.id])
  try {
    const current = await apiCall<StopWorkspaceDetail>(client => client.get(workspaceEndpoints.workspace(workspace.project_id, workspace.id)), true)
    if (destroyed || serial !== stopReadSerial || !canWrite.value) return
    if (!current || !sameWorkspaceUuid(current.id, workspace.id) || !sameWorkspaceUuid(current.project_id, workspace.project_id)
        || current.owner_user_id !== workspace.owner_user_id || !Number.isSafeInteger(current.version) || current.version < 1
        || current.version < workspace.version || !isStoppable(current)) {
      throw new Error('stop target changed')
    }
    const intent = parseStopIntent(current.stop_intent, current.version)
    if (current.stop_intent != null && !intent) throw new Error('stop intent invalid')
    // The dialog describes a fresh, exact session. Legacy unenriched details
    // remain strictly versioned; an intent may only be submitted as issued.
    const { stop_intent: _intent, ...details } = current
    const fresh = { ...workspace, ...details }
    stopConfirmWorkspace.value = fresh
    stopConfirmIntent.value = intent?.token ?? null
    stopForced.value = isStopForced(fresh)
    stopConfirmDialog.value = true
  } catch {
    if (destroyed || serial !== stopReadSerial) return
    operationFailure.value = { workspaceId: workspace.id, kind: 'stop',
      message: t('training_workspace.manager.notifications.stopIntentRefreshFailed', '无法确认当前工作区状态，请刷新后重新确认停止。') }
  } finally {
    const next = new Set(operatingIds.value)
    next.delete(workspace.id)
    operatingIds.value = next
  }
}

function consumeStopDeepLink() {
  const workspaceId = navigation.consumeStopTarget()
  if (workspaceId === null) return
  const workspace = rows.value.find(item => sameWorkspaceUuid(item.id, workspaceId))
  if (!workspace || !canWrite.value || !isStoppable(workspace)) {
    notify(t('training_workspace.manager.notifications.stopUnavailable', '此编辑会话当前不能停止，可能已结束或你没有操作权限'), 'warning')
    return
  }
  void stopWorkspace(workspace)
}

async function confirmStopWorkspace() {
  const workspace = stopConfirmWorkspace.value
  if (!workspace || !stopConfirmDialog.value || !canWrite.value) return
  const intent = stopConfirmIntent.value ?? undefined
  stopConfirmDialog.value = false
  stopConfirmWorkspace.value = null
  stopConfirmIntent.value = null
  await runOperation(workspace, 'stop', intent)
}

function deleteWorkspace(workspace: SessionRow) {
  deleteConfirmWorkspace.value = workspace
  deleteConfirmDialog.value = true
}

async function confirmDeleteWorkspace() {
  const workspace = deleteConfirmWorkspace.value
  if (!workspace) return
  deleteConfirmDialog.value = false
  await runOperation(workspace, 'delete')
}

function openResize(workspace: SessionRow) {
  if (!canWrite.value || !canResizeWorkspace(workspace)) return
  resizeWorkspace.value = workspace
  resizeDialog.value = true
}

async function submitResize(value: { diskBytes: number; diskInodes: number; reason: string }) {
  const workspace = resizeWorkspace.value
  if (!workspace || !canWrite.value || !canResizeWorkspace(rows.value.find(row => sameWorkspaceUuid(row.id, workspace.id)) || workspace)) return
  resizing.value = true
  try {
    await apiCall<OperationResult>(client => client.post(
      workspaceEndpoints.resize(workspace.project_id, workspace.id),
      {
        expected_version: workspace.version,
        idempotency_key: `workspace-resize:${workspace.id}:${workspace.version}:${crypto.randomUUID()}`,
        disk_bytes: value.diskBytes,
        disk_inodes: value.diskInodes,
        reason: value.reason,
      },
    ))
    resizeDialog.value = false
    notify(t('training_workspace.manager.notifications.storageUpdated', '存储配额已更新'), 'success')
    await refresh(true, true)
  } finally {
    resizing.value = false
  }
}

function openPolicy(workspace: SessionRow) {
  if (!canWrite.value || !canEditPolicy(workspace)) return
  policyError.value = ''
  policyWorkspace.value = workspace
  policyDialog.value = true
}

async function submitPolicy(value: WorkspacePolicySubmit) {
  const workspace = policyWorkspace.value
  if (!workspace || !canWrite.value || policySubmitting.value || !canEditPolicy(rows.value.find(row => sameWorkspaceUuid(row.id, workspace.id)) || workspace)) return
  policySubmitting.value = true
  policyError.value = ''
  try {
    await apiCall<OperationResult>(client => client.post(
      workspaceEndpoints.policy(workspace.project_id, workspace.id),
      {
        expected_version: workspace.version,
        idempotency_key: `workspace-policy:${workspace.id}:${workspace.version}:${crypto.randomUUID()}`,
        idle_timeout_minutes: value.idleTimeoutMinutes,
        max_runtime_minutes: value.maxRuntimeMinutes,
        reason: value.reason,
      },
    ), true)
    policyDialog.value = false
    notify(t('training_workspace.manager.notifications.policyUpdated', '运行策略已更新'), 'success')
    await refresh(true, true)
  } catch (error) {
    policyError.value = t(workspacePolicyFailureKey(error), '策略调整未完成，请重试。')
  } finally {
    policySubmitting.value = false
  }
}

function openRuntimeStatus(workspace: SessionRow) {
  navigation.open('runtime', workspace.id)
}

function showDiagnostics(workspace: SessionRow) {
  navigation.open('diagnostics', workspace.id)
}

function retryDiagnostics() {
  return details.refresh()
}

function showOperations(workspace: SessionRow) {
  navigation.open('operations', workspace.id)
}

function showTraffic(workspace: SessionRow) {
  navigation.open('traffic', workspace.id)
}

function resetFilters() {
  projectFilter.value = 'all'
  ownerFilter.value = 'all'
  stateFilter.value = 'all'
  activityFilter.value = 'all'
  search.value = ''
}
function applyMobileFilters() {
  // Filters are deliberately reactive; this action closes the mobile decision
  // point without issuing a second request or pretending to apply server state.
  return undefined
}

onMounted(() => {
  void refresh()
})
watch(stopConfirmDialog, open => {
  if (!open) { stopConfirmWorkspace.value = null; stopConfirmIntent.value = null }
})

onUnmounted(() => {
  stopReadSerial++
  destroyed = true
})
</script>

<template>
  <v-container fluid class="pa-0 workspace-manager">
    <div class="d-flex flex-wrap align-center ga-2 mb-4">
      <div>
        <div class="d-flex flex-wrap align-center ga-2">
          <h2 class="text-h5">{{ t('training_workspace.manager.title', '工作区管理') }}</h2>
          <v-chip size="small" variant="outlined" color="error">
            {{ t('training_workspace.manager.adminOnly', '仅管理员') }}
          </v-chip>
        </div>
      </div>
    </div>

    <section class="workspace-manager__filter-card mb-4">
      <div class="workspace-manager__filter-grid">
        <v-select
          v-model="projectFilter"
          :items="projectFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_workspace.manager.filter.projectLabel', '训练项目')"
          :aria-label="t('training_workspace.manager.filter.projectAria', '按训练项目筛选')"
        />
        <v-select
          v-model="ownerFilter"
          :items="ownerFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_workspace.manager.filter.userLabel', '用户')"
          :aria-label="t('training_workspace.manager.filter.userAria', '按用户筛选')"
        />
        <v-select
          v-model="stateFilter"
          :items="stateFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_workspace.manager.filter.stateLabel', '状态')"
          :aria-label="t('training_workspace.manager.filter.aria', '按状态筛选编辑会话')"
        />
        <v-select
          v-if="!tablet && !compactMobile"
          v-model="activityFilter"
          :items="activityFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_workspace.manager.filter.activityLabel', '最近活动')"
          :aria-label="t('training_workspace.manager.filter.activityAria', '按最近活动筛选')"
        />
        <v-text-field
          v-else-if="tablet"
          v-model="search"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          :label="t('training_workspace.manager.search.label', '搜索会话')"
          :placeholder="t('training_workspace.manager.search.placeholder', '用户 / 节点 / 会话 ID')"
          :aria-label="t('training_workspace.manager.search.aria', '搜索编辑会话')"
        />
        <div class="workspace-manager__filter-actions">
          <v-btn variant="text" prepend-icon="mdi-filter-remove" @click="resetFilters">
            {{ t('training_workspace.manager.actions.reset', '重置') }}
          </v-btn>
          <v-btn
            v-if="compactMobile"
            color="primary"
            prepend-icon="mdi-filter"
            @click="applyMobileFilters"
          >
            {{ t('training_workspace.manager.actions.filter', '筛选') }}
          </v-btn>
          <v-btn v-else variant="outlined" prepend-icon="mdi-refresh" :loading="busy" @click="refresh">
            {{ t('training_workspace.manager.actions.refresh', '刷新') }}
          </v-btn>
        </div>
      </div>
    </section>

    <v-alert v-if="operationFailure" type="error" variant="tonal" class="mb-4" role="alert">
      <div class="d-flex flex-wrap align-center ga-2">
        <span>{{ operationFailure.message }}</span>
        <v-spacer />
        <v-btn variant="text" :loading="operatingIds.has(operationFailure.workspaceId)" @click="retryFailedOperation">
          {{ operationFailure.kind === 'stop'
            ? t('training_workspace.manager.notifications.stopIntentReconfirm', '重新确认')
            : t('training_workspace.manager.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>
    <v-alert v-if="detailUnavailable" type="warning" variant="tonal" class="mb-4" role="alert">
      {{ detailUnavailable }}
      <v-btn variant="text" @click="navigation.close()">{{ t('training_workspace.manager.actions.close', '关闭') }}</v-btn>
    </v-alert>

    <PluginStateView
      :state="!initialLoaded && busy ? 'loading' : loadError ? 'error' : !rows.length && !busy ? 'empty' : 'ready'"
      skeleton-variant="table-rows"
      :skeleton-rows="5"
      :columns="6"
      :title="loadError ? t('training_workspace.manager.loadError', '加载失败') : t('training_workspace.manager.empty', '还没有私有编辑会话。')"
      :description="loadError || ''"
      :retry-text="t('training_workspace.manager.actions.retry', '重试')"
      @retry="refresh()"
    >
      <template v-if="loadForbidden" #error>
        <span class="text-body-2 text-medium-emphasis">{{ loadError }}</span>
      </template>
      <WorkspaceSessionTable
        v-model:page="listPage"
        :items="filteredRows"
        :loading="busy && rows.length === 0"
        :can-write="canWrite"
        :compact-mobile="compactMobile"
        :tablet="tablet"
        :items-per-page="itemsPerPage"
        :presentation="presentation"
        @update:page-size="updatePageSize"
        @refresh="refresh()"
        @action="handleSessionAction"
      />
    </PluginStateView>

    <v-card v-if="rows.length" variant="tonal" color="info" class="workspace-manager__help-card mt-4">
      <div class="d-flex align-start ga-3">
        <v-icon icon="mdi-information-outline" class="mt-1" />
        <div class="workspace-manager__help-content">
          <strong>{{ t('training_workspace.manager.help.title', '操作说明') }}</strong>
          <div class="workspace-manager__help-grid mt-2">
            <ul>
              <li>{{ t('training_workspace.manager.help.diagnostics', '查看诊断：查看会话的资源使用、日志与当前运行详情。') }}</li>
              <li>{{ t('training_workspace.manager.help.stop', '终止会话：立即停止会话运行，用户数据与配置会保留。') }}</li>
              <li>{{ t('training_workspace.manager.help.reclaim', '回收会话：清理已停止会话的资源与临时数据，不能撤销。') }}</li>
            </ul>
            <div class="workspace-manager__legend">
              <div><span class="workspace-manager__legend-dot workspace-manager__legend-dot--success" />{{ t('training_workspace.manager.help.running', '运行中：会话正在运行') }}</div>
              <div><span class="workspace-manager__legend-dot workspace-manager__legend-dot--warning" />{{ t('training_workspace.manager.help.idle', '空闲：会话处于空闲状态') }}</div>
              <div><span class="workspace-manager__legend-dot workspace-manager__legend-dot--default" />{{ t('training_workspace.manager.help.stopped', '已停止：会话已停止') }}</div>
              <div><span class="workspace-manager__legend-dot workspace-manager__legend-dot--error" />{{ t('training_workspace.manager.help.error', '异常：会话运行异常') }}</div>
            </div>
          </div>
        </div>
      </div>
    </v-card>

    <WorkspaceResizeDialog
      v-model="resizeDialog"
      :workspace="resizeWorkspace"
      :loading="resizing"
      @submit="submitResize"
    />

    <WorkspaceStopConfirmDialog
      v-model="stopConfirmDialog"
      :workspace="stopConfirmWorkspace"
      :loading="operatingIds.has(stopConfirmWorkspace?.id || '')"
      :forced="stopForced"
      @confirm="confirmStopWorkspace"
    />

    <v-dialog v-model="deleteConfirmDialog" max-width="560">
      <v-card>
        <v-card-title>{{ t('training_workspace.manager.reclaim.title', '回收编辑会话') }}</v-card-title>
        <v-card-text>
          <p>{{ t('training_workspace.manager.reclaim.confirm', '确定回收编辑会话“{name}”吗？', { name: deleteConfirmWorkspace?.name || '' }) }}</p>
          <v-alert type="warning" variant="tonal" density="compact">
            {{ t('training_workspace.manager.reclaim.warning', '停止运行时并按策略异步清理持久卷，此操作不可撤销。') }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn :disabled="operatingIds.has(deleteConfirmWorkspace?.id || '')" @click="deleteConfirmDialog = false">
            {{ t('training_workspace.manager.actions.cancel', '取消') }}
          </v-btn>
          <v-btn
            color="error"
            :loading="operatingIds.has(deleteConfirmWorkspace?.id || '')"
            @click="confirmDeleteWorkspace"
          >
            {{ t('training_workspace.manager.actions.reclaim', '回收编辑会话') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <WorkspaceSessionDetailDrawer
      v-model="detailDrawer"
      :compact-mobile="compactMobile"
      :panel="detailKind"
      :workspace="details.selected.value?.workspace || null"
      :loading="details.loading.value"
      :error="detailError"
      :operations="operations"
      :traffic-summary="trafficSummary"
      :now-ms="nowMs"
      :format-time="formatTime"
      :format-bytes="formatBytes"
      :format-duration="formatDuration"
      @refresh="details.refresh()"
    />

    <WorkspaceDiagnosticsDialog
      v-model="diagnosticsDialog"
      :project-name="diagnosticsWorkspace?.project_name || ''"
      :diagnostics="diagnosticsData"
      :loading="diagnosticsLoading"
      :error="diagnosticsError"
      @retry="retryDiagnostics"
    />

    <WorkspacePolicyDialog
      v-model="policyDialog"
      :workspace="policyWorkspace"
      :template-label="policyWorkspace ? templateName(policyWorkspace.runtime_template_version_id) : ''"
      :policy-name="policyWorkspace ? policyName(policyWorkspace) : ''"
      :state-label="policyWorkspace ? stateLabel(policyWorkspace.state) : ''"
      :state-color="policyWorkspace ? stateColor(policyWorkspace.state) : 'default'"
      :loading="policySubmitting"
      :error="policyError"
      @submit="submitPolicy"
    />
  </v-container>
</template>

<style scoped>
.workspace-manager { max-width: var(--sm-page-max-width, 1600px); }
.workspace-manager__summary { color: rgba(var(--v-theme-on-surface), .66); font-size: .9rem; margin: 3px 0 0; }
.workspace-manager__filter-card { padding: 0; }
.workspace-manager__filter-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)) auto; gap: 16px; align-items: end; }
.workspace-manager__filter-actions { display: flex; align-items: center; justify-content: flex-end; gap: 8px; white-space: nowrap; }
.workspace-manager__help-card { padding: 16px; }
.workspace-manager__help-grid { display: grid; grid-template-columns: 1.4fr 1fr; gap: 24px; }
.workspace-manager__help-grid ul { margin: 0; padding-inline-start: 20px; }
.workspace-manager__legend { display: grid; gap: 7px; }
.workspace-manager__legend-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-inline-end: 8px; }
.workspace-manager__legend-dot--success { background: rgb(var(--v-theme-success)); }
.workspace-manager__legend-dot--warning { background: rgb(var(--v-theme-warning)); }
.workspace-manager__legend-dot--default { background: rgb(var(--v-theme-on-surface-variant)); }
.workspace-manager__legend-dot--error { background: rgb(var(--v-theme-error)); }
@media (max-width: 1279px) {
  .workspace-manager__filter-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .workspace-manager__filter-actions { grid-column: 1 / -1; justify-content: flex-end; }
}
@media (max-width: 600px) {
  .workspace-manager__filter-card { padding: 0; }
  .workspace-manager__filter-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .workspace-manager__filter-grid > :nth-child(3) { grid-column: 1 / 2; }
  .workspace-manager__filter-actions { grid-column: 2 / 3; justify-content: flex-end; flex-wrap: wrap; }
  .workspace-manager__help-grid { grid-template-columns: 1fr; gap: 16px; }
  .workspace-manager__help-card { padding: 12px; }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认 background: transparent，宿主只在暗色补底
   （.v-theme--dark .v-card），亮色下筛选卡与表格卡会直接透出页面背景，出现"卡片少底色"。
   此处按宿主设计语言补齐 surface 底色；tonal 卡的 underlay 叠加在 surface 之上，不影响其色调。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
