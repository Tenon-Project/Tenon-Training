<script setup lang="ts">
import { computed } from 'vue'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import { useWorkspaceOperationError } from '../composables/useWorkspaceOperationError.ts'
import WorkspaceRuntimeStatus from './WorkspaceRuntimeStatus.vue'
import type { WorkspaceDiagnostics } from '../types/workspaceDiagnostics.ts'


const props = defineProps<{
  modelValue: boolean
  projectName: string
  diagnostics: WorkspaceDiagnostics | null
  loading: boolean
  error: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'retry'): void
}>()

const { t } = useWorkspaceI18n()
const { operationErrorMessage } = useWorkspaceOperationError()
const workspace = computed(() => props.diagnostics?.workspace || null)
const runtime = computed(() => props.diagnostics?.runtime || null)
const traffic = computed(() => props.diagnostics?.traffic || null)
const latestOperation = computed(() => props.diagnostics?.latest_operation || null)

function stateFallback(state: string): string {
  const fallbacks: Record<string, string> = {
    pending: '初始化中',
    provisioning: '配置仓库中',
    stopped: '已停止',
    queued: '排队中',
    starting: '启动中',
    running: '运行中',
    idle: '空闲',
    stopping: '停止中',
    dormant: '休眠',
    failed: '操作失败',
    expired: '已过期',
    error: '异常',
    deleting: '回收中',
  }
  return fallbacks[state] || '未知状态'
}

function stateLabel(state: string): string {
  return t(`training_workspace.manager.states.${state}`, stateFallback(state))
}

function stateColor(state: string): string {
  if (state === 'running') return 'success'
  if (state === 'idle') return 'warning'
  if (['pending', 'provisioning', 'queued', 'starting', 'stopping', 'deleting'].includes(state)) return 'info'
  if (['failed', 'error', 'expired'].includes(state)) return 'error'
  return 'default'
}

function formatBytes(value: number): string {
  if (!Number.isSafeInteger(value) || value < 0) return t('training_workspace.manager.noValue', '暂无')
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let amount = value
  let unit = 0
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024
    unit += 1
  }
  return `${amount.toFixed(Number.isInteger(amount) ? 0 : 1)} ${units[unit]}`
}

function formatTime(value: string | null | undefined): string {
  if (!value) return t('training_workspace.manager.noValue', '暂无')
  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp)
    ? new Date(timestamp).toLocaleString()
    : t('training_workspace.manager.invalidTime', '时间无效')
}

function operationLabel(kind: string): string {
  const fallback: Record<string, string> = {
    create: '创建',
    start: '启动',
    stop: '停止',
    delete: '回收',
    resize: '调整存储',
    policy_update: '调整策略',
  }
  return fallback[kind]
    ? t(`training_workspace.manager.operationKinds.${kind}`, fallback[kind])
    : t('training_workspace.manager.operationKinds.unknown', '其他操作')
}

function operationStateLabel(state: string): string {
  const fallback: Record<string, string> = {
    pending: '等待执行',
    running: '执行中',
    succeeded: '成功',
    failed: '失败',
    cancelled: '已取消',
  }
  return fallback[state]
    ? t(`training_workspace.manager.operationStates.${state}`, fallback[state])
    : t('training_workspace.manager.operationStates.unknown', '未知状态')
}

function operationStateColor(state: string): string {
  if (state === 'succeeded') return 'success'
  if (state === 'failed' || state === 'cancelled') return 'error'
  if (state === 'pending' || state === 'running') return 'info'
  return 'default'
}
</script>

<template>
  <v-dialog
    :model-value="modelValue"
    max-width="980"
    scrollable
    :close-on-back="false"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="workspace-diagnostics-dialog">
      <v-card-title class="workspace-diagnostics-dialog__title">
        <v-icon icon="mdi-stethoscope" />
        <span>{{ t('training_workspace.diagnostics.title', '编辑会话访问诊断') }}</span>
        <v-chip size="small" color="primary" variant="tonal">
          {{ t('training_workspace.manager.adminOnly', '仅管理员') }}
        </v-chip>
        <v-spacer />
        <v-btn
          icon="mdi-close"
          size="small"
          variant="text"
          :aria-label="t('training_workspace.diagnostics.closeAria', '关闭诊断')"
          @click="emit('update:modelValue', false)"
        />
      </v-card-title>

      <v-divider />

      <v-card-text>
        <v-progress-linear
          v-if="loading"
          indeterminate
          :aria-label="t('training_workspace.diagnostics.loading', '正在加载诊断信息')"
          class="mb-4"
        />
        <v-alert v-if="error" type="error" variant="tonal" class="mb-4">
          <div class="d-flex flex-wrap align-center ga-2">
            <span>{{ error }}</span>
            <v-spacer />
            <v-btn variant="text" @click="emit('retry')">
              {{ t('training_workspace.manager.actions.retry', '重试') }}
            </v-btn>
          </div>
        </v-alert>

        <template v-if="workspace && runtime && traffic">
          <div class="workspace-diagnostics-dialog__context">
            <div class="workspace-diagnostics-dialog__context-item">
              <span class="text-caption text-medium-emphasis">{{ t('training_workspace.diagnostics.context.user', '用户') }}</span>
              <strong>{{ workspace.owner_name || t('training_workspace.manager.table.ownerFallback', '未知用户') }}</strong>
              <span class="text-caption text-medium-emphasis">{{ workspace.owner_email || t('training_workspace.manager.table.emailFallback', '—') }}</span>
            </div>
            <div class="workspace-diagnostics-dialog__context-item">
              <span class="text-caption text-medium-emphasis">{{ t('training_workspace.diagnostics.context.project', '训练项目') }}</span>
              <strong>{{ projectName }}</strong>
              <span class="text-caption text-medium-emphasis">{{ workspace.name }}</span>
            </div>
            <div class="workspace-diagnostics-dialog__context-item">
              <span class="text-caption text-medium-emphasis">{{ t('training_workspace.diagnostics.context.state', '当前状态') }}</span>
              <v-chip size="small" :color="stateColor(workspace.state)" variant="tonal">
                {{ stateLabel(workspace.state) }}
              </v-chip>
            </div>
          </div>

          <div class="workspace-diagnostics-dialog__grid mt-4">
            <section class="workspace-diagnostics-dialog__section">
              <h3 class="workspace-diagnostics-dialog__section-title">{{ t('training_workspace.diagnostics.runtime.title', '运行时状态') }}</h3>
              <div class="workspace-diagnostics-dialog__facts workspace-diagnostics-dialog__section-body">
                <div><span>{{ t('training_workspace.diagnostics.runtime.expected', '期望状态') }}</span><strong>{{ stateLabel(workspace.desired_state) }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.runtime.binding', '绑定状态') }}</span><strong>{{ t(`training_workspace.diagnostics.bindingStates.${runtime.binding_state}`, runtime.binding_state || '未绑定') }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.runtime.pool', '运行池') }}</span><strong>{{ runtime.pool_name || t('training_workspace.manager.unknownPool', '不可用') }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.runtime.placement', '运行节点') }}</span><strong>{{ runtime.placement_available ? t('training_workspace.diagnostics.runtime.allocated', '已分配') : t('training_workspace.diagnostics.runtime.pending', '尚未分配') }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.runtime.syncedAt', '绑定同步') }}</span><strong>{{ formatTime(runtime.synced_at) }}</strong></div>
              </div>
            </section>

            <section class="workspace-diagnostics-dialog__section">
              <h3 class="workspace-diagnostics-dialog__section-title">{{ t('training_workspace.diagnostics.activity.title', '活动与进程') }}</h3>
              <div class="workspace-diagnostics-dialog__facts workspace-diagnostics-dialog__section-body">
                <div><span>{{ t('training_workspace.diagnostics.activity.lastActivity', '最近活动') }}</span><strong>{{ formatTime(workspace.last_activity_at) }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.activity.lastStarted', '最近启动') }}</span><strong>{{ formatTime(workspace.last_started_at) }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.activity.runtimeStatus', '状态采集') }}</span><strong>{{ formatTime(workspace.runtime_status_at) }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.activity.terminals', '活动终端') }}</span><strong>{{ workspace.active_terminal_count }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.activity.tasks', '活动任务') }}</span><strong>{{ workspace.active_task_count }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.activity.debug', '调试会话') }}</span><strong>{{ workspace.debug_active ? t('training_workspace.diagnostics.activity.active', '运行中') : t('training_workspace.diagnostics.activity.inactive', '无') }}</strong></div>
              </div>
            </section>
          </div>

          <section class="workspace-diagnostics-dialog__section mt-4">
            <h3 class="workspace-diagnostics-dialog__section-title">{{ t('training_workspace.diagnostics.storage.title', '存储与工作树') }}</h3>
            <div class="workspace-diagnostics-dialog__section-body">
              <WorkspaceRuntimeStatus :workspace="workspace" :now-ms="Date.now()" />
            </div>
          </section>

          <div class="workspace-diagnostics-dialog__grid mt-4">
            <section class="workspace-diagnostics-dialog__section">
              <h3 class="workspace-diagnostics-dialog__section-title">{{ t('training_workspace.diagnostics.traffic.title', '流量汇总') }}</h3>
              <div v-if="traffic.window_count" class="workspace-diagnostics-dialog__facts workspace-diagnostics-dialog__section-body">
                <div><span>{{ t('training_workspace.manager.traffic.ingressLabel', '传入') }}</span><strong>{{ formatBytes(traffic.ingress_bytes) }}</strong></div>
                <div><span>{{ t('training_workspace.manager.traffic.egressLabel', '传出') }}</span><strong>{{ formatBytes(traffic.egress_bytes) }}</strong></div>
                <div><span>{{ t('training_workspace.manager.traffic.connectionsLabel', '峰值连接') }}</span><strong>{{ traffic.peak_connections }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.traffic.windows', '统计窗口') }}</span><strong>{{ traffic.window_count }}</strong></div>
              </div>
              <div v-else class="workspace-diagnostics-dialog__section-body text-medium-emphasis">
                {{ t('training_workspace.manager.traffic.empty', '暂无流量用量。') }}
              </div>
            </section>

            <section class="workspace-diagnostics-dialog__section">
              <h3 class="workspace-diagnostics-dialog__section-title">{{ t('training_workspace.diagnostics.operation.title', '最近运行操作') }}</h3>
              <div v-if="latestOperation" class="workspace-diagnostics-dialog__facts workspace-diagnostics-dialog__section-body">
                <div><span>{{ t('training_workspace.diagnostics.operation.kind', '操作类型') }}</span><strong>{{ operationLabel(latestOperation.kind) }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.operation.state', '操作状态') }}</span><v-chip size="small" :color="operationStateColor(latestOperation.state)" variant="tonal">{{ operationStateLabel(latestOperation.state) }}</v-chip></div>
                <div><span>{{ t('training_workspace.diagnostics.operation.attempts', '尝试次数') }}</span><strong>{{ latestOperation.attempts }}</strong></div>
                <div><span>{{ t('training_workspace.diagnostics.operation.updatedAt', '更新时间') }}</span><strong>{{ formatTime(latestOperation.updated_at) }}</strong></div>
                <div v-if="latestOperation.error_message" class="workspace-diagnostics-dialog__fact-error"><span>{{ t('training_workspace.diagnostics.operation.failureReason', '失败原因') }}</span><strong>{{ operationErrorMessage(latestOperation.error_code) }}</strong></div>
              </div>
              <div v-else class="workspace-diagnostics-dialog__section-body text-medium-emphasis">
                {{ t('training_workspace.diagnostics.operation.empty', '暂无运行操作记录。') }}
              </div>
            </section>
          </div>

          <v-alert type="info" variant="tonal" density="compact" class="mt-4">
            {{ t('training_workspace.diagnostics.sourceNote', '诊断数据可能存在短暂延迟，请结合采集时间判断。') }}
          </v-alert>
        </template>
      </v-card-text>

      <v-card-actions>
        <v-spacer />
        <v-btn @click="emit('update:modelValue', false)">{{ t('training_workspace.manager.actions.close', '关闭') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.workspace-diagnostics-dialog { max-height: min(90vh, 900px); }
.workspace-diagnostics-dialog__title { display: flex; align-items: center; gap: 10px; min-width: 0; }
.workspace-diagnostics-dialog__title > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.workspace-diagnostics-dialog__context { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.workspace-diagnostics-dialog__context-item { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.workspace-diagnostics-dialog__context-item strong { overflow-wrap: anywhere; }
.workspace-diagnostics-dialog__grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.workspace-diagnostics-dialog__section { min-width: 0; padding: 16px; border: 0; border-radius: var(--sm-radius, 8px); background: var(--sm-panel-soft); }
.workspace-diagnostics-dialog__section-title { margin: 0 0 12px; font-size: 1rem; font-weight: 600; line-height: 1.4; }
.workspace-diagnostics-dialog__section-body { min-width: 0; }
.workspace-diagnostics-dialog__facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 24px; }
.workspace-diagnostics-dialog__facts > div { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.workspace-diagnostics-dialog__facts strong { overflow-wrap: anywhere; }
.workspace-diagnostics-dialog__fact-error strong { color: rgb(var(--v-theme-error)); }
@media (max-width: 700px) {
  .workspace-diagnostics-dialog__context,
  .workspace-diagnostics-dialog__grid,
  .workspace-diagnostics-dialog__facts { grid-template-columns: 1fr; }
  .workspace-diagnostics-dialog__title { gap: 6px; }
  .workspace-diagnostics-dialog__title > span { font-size: .98rem; }
}
</style>
