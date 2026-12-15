<template>
  <v-card class="workspace-project-summary" elevation="0">
    <v-card-text class="workspace-project-summary__content">
      <span class="workspace-project-summary__icon" aria-hidden="true">
        <v-icon icon="mdi-monitor-dashboard" size="24" />
      </span>
      <div class="workspace-project-summary__copy">
        <div class="workspace-project-summary__heading">
          <h2>{{ t('training_workspace.projectSummary.title', '工作区') }}</h2>
          <v-icon icon="mdi-chevron-right" size="20" aria-hidden="true" />
        </div>
        <div v-if="loadingState === 'loading'" class="workspace-project-summary__loading" aria-live="polite">
          <v-progress-circular indeterminate color="primary" size="16" width="2" />
          <span>{{ t('training_workspace.projectSummary.loading', '正在加载工作区状态') }}</span>
        </div>
        <div v-else-if="loadingState === 'error'" class="workspace-project-summary__error" role="status">
          <span>{{ t('training_workspace.projectSummary.loadFailed', '工作区状态暂时不可用') }}</span>
          <v-btn variant="text" color="warning" size="small" @click="loadSummary">
            {{ t('training_workspace.projectSummary.retry', '重试') }}
          </v-btn>
        </div>
        <div v-else-if="loadingState === 'unavailable'" class="workspace-project-summary__state">
          <span class="workspace-project-summary__dot workspace-project-summary__dot--muted" aria-hidden="true" />
          <span>{{ t('training_workspace.projectSummary.noPermission', '当前账户没有工作区访问权限') }}</span>
        </div>
        <div v-else class="workspace-project-summary__state">
          <span class="workspace-project-summary__dot" :class="`workspace-project-summary__dot--${stateTone}`" aria-hidden="true" />
          <strong>{{ summaryLabel }}</strong>
        </div>
      </div>
      <v-btn
        v-if="props.canOpen && loadingState !== 'error' && loadingState !== 'unavailable'"
        class="workspace-project-summary__action"
        variant="outlined"
        color="primary"
        size="small"
        :aria-label="isAdmin ? t('training_workspace.projectSummary.manageAria', '打开工作区会话管理') : t('training_workspace.projectSummary.openAria', '打开私有编辑会话')"
        @click="emit('open')"
      >
        {{ isAdmin ? t('training_workspace.projectSummary.manage', '查看会话管理') : t('training_workspace.projectSummary.open', '打开工作区') }}
      </v-btn>
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useWorkspaceApi } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'

interface WorkspaceProjection {
  id: string
  name: string
  state: string
  version: number
  last_activity_at?: string | null
}

interface WorkspaceCollection {
  items: unknown[]
}

interface PrivateEditorProjection {
  workspace: unknown | null
}

type LoadState = 'loading' | 'ready' | 'unavailable' | 'error'
type StateTone = 'success' | 'info' | 'warning' | 'error' | 'muted'

const props = withDefaults(defineProps<{
  projectId: string
  canOpen?: boolean
}>(), {
  canOpen: false,
})

const emit = defineEmits<{
  open: []
}>()

const { apiCall, hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const loadingState = ref<LoadState>('loading')
const workspaces = ref<WorkspaceProjection[]>([])
const privateWorkspace = ref<WorkspaceProjection | null>(null)
const isAdmin = computed(() => hasPermission('plugin.manage'))
const canReadSummary = computed(() => isAdmin.value || hasPermission('plugin.training-workspace.workspace.write'))
let request: AbortController | undefined

const runningCount = computed(() => workspaces.value.filter(item => item.state === 'running' || item.state === 'idle').length)
const summaryLabel = computed(() => {
  if (isAdmin.value) {
    return runningCount.value > 0
      ? t('training_workspace.projectSummary.runningCount', '{count} 个运行中', { count: runningCount.value })
      : t('training_workspace.projectSummary.noneRunning', '暂无运行中的工作区')
  }
  if (!privateWorkspace.value) return t('training_workspace.projectSummary.privateEmpty', '尚未准备私有编辑会话')
  return stateLabel(privateWorkspace.value.state)
})

const stateTone = computed<StateTone>(() => {
  const state = privateWorkspace.value?.state
  if (isAdmin.value) return runningCount.value > 0 ? 'success' : 'muted'
  if (state === 'running' || state === 'idle') return 'success'
  if (state === 'failed') return 'error'
  if (state === 'stopping') return 'warning'
  if (state) return 'info'
  return 'muted'
})

async function loadSummary(): Promise<void> {
  request?.abort()
  const projectId = props.projectId
  workspaces.value = []
  privateWorkspace.value = null
  if (!canReadSummary.value) {
    loadingState.value = 'unavailable'
    return
  }
  const controller = new AbortController()
  request = controller
  loadingState.value = 'loading'
  try {
    if (isAdmin.value) {
      const result = await apiCall<WorkspaceCollection>(client => client.get(workspaceEndpoints.workspaces(projectId), { signal: controller.signal }), true)
      if (controller.signal.aborted) return
      const parsed = parseWorkspaceCollection(result)
      if (!parsed) throw new Error('workspace summary response is invalid')
      workspaces.value = parsed
      privateWorkspace.value = null
    } else {
      const result = await apiCall<PrivateEditorProjection>(client => client.get(workspaceEndpoints.privateEditor(projectId), { signal: controller.signal }), true)
      if (controller.signal.aborted) return
      const parsed = parsePrivateEditor(result)
      if (parsed === undefined) throw new Error('private editor response is invalid')
      privateWorkspace.value = parsed
      workspaces.value = []
    }
    loadingState.value = 'ready'
  } catch {
    if (controller.signal.aborted) return
    workspaces.value = []
    privateWorkspace.value = null
    loadingState.value = 'error'
  }
}

function parseWorkspaceCollection(value: WorkspaceCollection | null): WorkspaceProjection[] | null {
  if (!value || !Array.isArray(value.items)) return null
  const result: WorkspaceProjection[] = []
  for (const item of value.items) {
    const parsed = parseWorkspace(item)
    if (!parsed) return null
    result.push(parsed)
  }
  return result
}

function parsePrivateEditor(value: PrivateEditorProjection | null): WorkspaceProjection | null | undefined {
  if (!value || !Object.prototype.hasOwnProperty.call(value, 'workspace')) return undefined
  return value.workspace === null ? null : parseWorkspace(value.workspace)
}

function parseWorkspace(value: unknown): WorkspaceProjection | null {
  if (!isRecord(value)) return null
  const id = value.id
  const name = value.name
  const state = value.state
  const version = value.version
  const lastActivity = value.last_activity_at
  if (
    typeof id !== 'string' || !id
    || typeof name !== 'string'
    || typeof state !== 'string' || !state
    || typeof version !== 'number' || !Number.isInteger(version) || version < 1
    || (lastActivity !== undefined && lastActivity !== null && typeof lastActivity !== 'string')
  ) return null
  return {
    id,
    name,
    state,
    version,
    last_activity_at: lastActivity === undefined ? null : lastActivity,
  }
}

function stateLabel(state: string): string {
  const labels: Record<string, { key: string; fallback: string }> = {
    pending: { key: 'pending', fallback: '等待中' },
    provisioning: { key: 'provisioning', fallback: '准备中' },
    queued: { key: 'queued', fallback: '排队中' },
    starting: { key: 'starting', fallback: '启动中' },
    running: { key: 'running', fallback: '运行中' },
    idle: { key: 'idle', fallback: '空闲' },
    stopping: { key: 'stopping', fallback: '停止中' },
    stopped: { key: 'stopped', fallback: '已停止' },
    dormant: { key: 'dormant', fallback: '休眠' },
    failed: { key: 'failed', fallback: '失败' },
  }
  const entry = labels[state]
  return entry ? t(`training_workspace.projectSummary.states.${entry.key}`, entry.fallback) : t('training_workspace.projectSummary.states.unknown', '状态未知')
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

watch([() => props.projectId, canReadSummary, isAdmin], () => {
  void loadSummary()
}, { immediate: true, flush: 'sync' })
onBeforeUnmount(() => request?.abort())
</script>

<style scoped>
.workspace-project-summary {
  min-width: 0;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), 0.66);
  border-radius: 9px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.workspace-project-summary__content {
  display: flex;
  align-items: flex-start;
  min-height: 116px;
  gap: 14px;
  padding: 18px 20px;
}

.workspace-project-summary__icon {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 9px;
  color: rgb(var(--v-theme-info));
  background: rgba(var(--v-theme-info), 0.1);
}

.workspace-project-summary__copy {
  display: grid;
  flex: 1;
  align-content: start;
  min-width: 0;
  gap: 7px;
}

.workspace-project-summary__heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.workspace-project-summary__heading h2 {
  overflow: hidden;
  margin: 0;
  font-size: 16px;
  font-weight: 680;
  line-height: 1.35;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.workspace-project-summary__heading .v-icon {
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.workspace-project-summary__copy p {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 12px;
}

.workspace-project-summary__state,
.workspace-project-summary__loading,
.workspace-project-summary__error {
  display: flex;
  align-items: center;
  min-width: 0;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: 13px;
  gap: 8px;
}

.workspace-project-summary__state strong {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 650;
}

.workspace-project-summary__dot {
  display: inline-block;
  flex: 0 0 auto;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: rgb(var(--v-theme-info));
}

.workspace-project-summary__dot--success { background: rgb(var(--v-theme-success)); }
.workspace-project-summary__dot--info { background: rgb(var(--v-theme-info)); }
.workspace-project-summary__dot--warning { background: rgb(var(--v-theme-warning)); }
.workspace-project-summary__dot--error { background: rgb(var(--v-theme-error)); }
.workspace-project-summary__dot--muted { background: rgba(var(--v-theme-on-surface), 0.4); }

.workspace-project-summary__error {
  color: rgb(var(--v-theme-warning));
}

.workspace-project-summary__action {
  flex: 0 0 auto;
  align-self: center;
}

@media (max-width: 1100px) {
  .workspace-project-summary__content {
    padding: 16px;
  }
}

@media (max-width: 600px) {
  .workspace-project-summary__content {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    align-items: start;
    min-height: 132px;
    flex-wrap: nowrap;
    padding: 12px;
    gap: 7px 8px;
  }

  .workspace-project-summary__icon {
    width: 30px;
    height: 30px;
  }

  .workspace-project-summary__heading h2 {
    font-size: 13px;
    line-height: 1.3;
  }

  .workspace-project-summary__heading .v-icon {
    display: none;
  }

  .workspace-project-summary__copy {
    width: 100%;
    gap: 5px;
  }

  .workspace-project-summary__copy p {
    display: -webkit-box;
    overflow: hidden;
    font-size: 11px;
    line-height: 1.35;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
  }

  .workspace-project-summary__state,
  .workspace-project-summary__loading,
  .workspace-project-summary__error {
    align-items: flex-start;
    font-size: 11px;
    line-height: 1.35;
    gap: 5px;
  }

  .workspace-project-summary__state strong {
    overflow-wrap: anywhere;
  }

  .workspace-project-summary__action {
    grid-column: 1 / -1;
    width: 100%;
    min-width: 0;
    margin: 0;
    padding-inline: 4px;
    font-size: 11px;
  }
}
</style>
