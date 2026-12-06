<script setup lang="ts">
import { computed } from 'vue'
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import WorkspaceRuntimeStatus from './WorkspaceRuntimeStatus.vue'
import type { SessionRow, WorkspaceOperation, WorkspaceTrafficSummary } from '../types/workspaceSession.ts'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import { useWorkspaceOperationError } from '../composables/useWorkspaceOperationError.ts'
import { useWorkspaceOperationPresentation } from '../composables/useWorkspaceOperationPresentation.ts'

const props = defineProps<{
  modelValue: boolean
  compactMobile: boolean
  panel: string
  workspace: SessionRow | null
  loading: boolean
  error: string
  operations: WorkspaceOperation[]
  trafficSummary: WorkspaceTrafficSummary | null
  nowMs: number
  formatTime: (value: string | null) => string
  formatBytes: (value: number) => string
  formatDuration: (value: number) => string
}>()
const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'refresh'): void
}>()
const { t } = useWorkspaceI18n()
const { operationErrorMessage } = useWorkspaceOperationError()
const { operationKindLabel, operationStateLabel, operationStateColor } = useWorkspaceOperationPresentation()
const panelIcon = computed(() => props.panel === 'operations' ? 'mdi-history' : props.panel === 'traffic' ? 'mdi-chart-line' : 'mdi-monitor')
const panelTitle = computed(() => props.panel === 'operations'
  ? t('training_workspace.manager.operationTitle', '操作记录')
  : props.panel === 'traffic' ? t('training_workspace.manager.traffic.title', '流量用量')
    : t('training_workspace.manager.runtimeTitle', '运行状态'))

</script>

<template>
  <component
    :is="compactMobile ? 'v-bottom-sheet' : 'v-navigation-drawer'"
    :model-value="modelValue"
    @update:model-value="emit('update:modelValue', $event)"
    v-bind="compactMobile ? { location: 'bottom', closeOnBack: false } : { location: 'right', width: 520, temporary: true, disableRouteWatcher: true }"
    :class="compactMobile ? 'sm-bottom-sheet' : 'workspace-manager__detail-drawer'"
  >
    <section v-if="modelValue && ['operations', 'traffic', 'runtime'].includes(panel)" class="sm-detail-panel" :class="{ 'sm-bottom-sheet__surface': compactMobile }">
      <header class="sm-detail-panel__header">
        <PluginSheetHandle v-if="compactMobile" :label="t('training_workspace.sheet.close', '向下拖动或点击关闭')" @close="emit('update:modelValue', false)" />
        <div class="workspace-manager__detail-heading">
          <div v-if="compactMobile" class="text-overline text-primary">{{ panelTitle }}</div>
          <div class="sm-detail-panel__heading">
          <v-icon v-if="!compactMobile" :icon="panelIcon" color="primary" size="28" />
          <PluginExpandableTitle :title="compactMobile ? (workspace?.name || t('training_workspace.manager.workspaceFallback', '编辑会话')) : `${workspace?.name || t('training_workspace.manager.workspaceFallback', '编辑会话')} · ${panelTitle}`" :reset-key="`${workspace?.id || ''}:${panel}`" :collapsible="compactMobile" :expand-label="t('training_workspace.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_workspace.sheet.collapseTitle', '收起标题')" />
          </div>
        </div>
        <div class="sm-detail-panel__tools">
          <v-btn v-if="panel === 'operations'" icon="mdi-refresh" size="small" variant="text"
            :loading="loading" :disabled="loading"
            :aria-label="t('training_workspace.manager.actions.refresh', '刷新')"
            :title="t('training_workspace.manager.actions.refresh', '刷新')" @click="emit('refresh')" />
          <v-btn icon="mdi-close" size="small" variant="text" color="primary"
            :aria-label="t('training_workspace.manager.actions.close', '关闭')"
            :title="t('training_workspace.manager.actions.close', '关闭')" @click="emit('update:modelValue', false)" />
        </div>
      </header>
      <div v-if="panel === 'operations'" class="sm-detail-panel__body">
          <v-progress-linear v-if="loading" indeterminate :aria-label="t('training_workspace.manager.operationsLoading', '正在加载操作记录')" />
          <v-alert v-else-if="error" type="error" variant="tonal" role="alert">
            {{ error }}
            <v-btn variant="text" @click="emit('refresh')">{{ t('training_workspace.manager.actions.retry', '重试') }}</v-btn>
          </v-alert>
          <v-alert v-else-if="!operations.length" type="info" variant="tonal">
            {{ t('training_workspace.manager.noOperations', '暂无操作记录。') }}
          </v-alert>
          <div v-else class="workspace-manager__operations-table-wrapper">
            <v-table density="compact" class="workspace-manager__operations-table sm-list-table">
              <thead>
                <tr>
                  <th>{{ t('training_workspace.manager.table.operation', '操作') }}</th>
                  <th>{{ t('training_workspace.manager.table.state', '状态') }}</th>
                  <th>{{ t('training_workspace.manager.table.result', '结果') }}</th>
                  <th>{{ t('training_workspace.manager.table.updatedAt', '更新时间') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="operation in operations" :key="operation.id">
                  <td>
                    <div>{{ operationKindLabel(operation.kind) }}</div>
                    <div class="text-caption text-medium-emphasis">
                      {{ t('training_workspace.manager.operationMeta', '执行记录 · 尝试 {attempts} 次', { attempts: operation.attempts }) }}
                    </div>
                  </td>
                  <td>
                    <v-chip size="small" :color="operationStateColor(operation.state)" variant="tonal" class="workspace-manager__operation-state" :title="operationStateLabel(operation.state)" :aria-label="operationStateLabel(operation.state)">
                      {{ operationStateLabel(operation.state) }}
                    </v-chip>
                  </td>
                  <td class="operation-result-cell">
                    <div v-if="operation.result.job_id">
                      {{ t('training_workspace.manager.result.jobAvailable', '已关联训练任务') }}
                    </div>
                    <div v-if="operation.result.snapshot_id" class="text-caption text-medium-emphasis">
                      {{ t('training_workspace.manager.result.snapshotAvailable', '已生成代码版本') }}
                    </div>
                    <div v-if="operation.result.reason" class="text-caption text-medium-emphasis">
                      {{ t('training_workspace.manager.result.reason', '调整原因：') }}{{ operation.result.reason }}
                    </div>
                    <v-alert
                      v-if="operation.result.forced_with_unsaved_risk"
                      type="warning"
                      density="compact"
                      variant="text"
                    >
                      {{ t('training_workspace.manager.result.unsavedRisk', '此次强制停止存在未保存内容风险。') }}
                    </v-alert>
                    <div v-if="operation.error_message" class="text-error">
                      {{ operationErrorMessage(operation.error_code) }}
                    </div>
                    <span
                      v-if="!operation.result.job_id && !operation.result.snapshot_id && !operation.result.reason && !operation.error_message"
                      class="text-medium-emphasis"
                    >
                      —
                    </span>
                  </td>
                  <td>{{ formatTime(operation.updated_at) }}</td>
                </tr>
              </tbody>
            </v-table>
          </div>

      </div>
      <div v-else-if="panel === 'traffic'" class="sm-detail-panel__body">
          <v-progress-linear v-if="loading" indeterminate :aria-label="t('training_workspace.manager.traffic.loading', '正在加载流量用量')" />
          <v-alert v-else-if="error" type="error" variant="tonal" role="alert">
            {{ error }}
            <v-btn variant="text" @click="emit('refresh')">{{ t('training_workspace.manager.actions.retry', '重试') }}</v-btn>
          </v-alert>
          <div v-else-if="trafficSummary && trafficSummary.window_count > 0" class="d-flex flex-wrap ga-3 traffic-summary">
            <v-chip variant="tonal">{{ t('training_workspace.manager.traffic.ingress', '传入 {value}', { value: formatBytes(trafficSummary.ingress_bytes) }) }}</v-chip>
            <v-chip variant="tonal">{{ t('training_workspace.manager.traffic.egress', '传出 {value}', { value: formatBytes(trafficSummary.egress_bytes) }) }}</v-chip>
            <v-chip variant="tonal">{{ t('training_workspace.manager.traffic.connections', '峰值连接 {value}', { value: trafficSummary.peak_connections }) }}</v-chip>
            <v-chip variant="tonal">{{ t('training_workspace.manager.traffic.active', '活跃 {value}', { value: formatDuration(trafficSummary.active_milliseconds) }) }}</v-chip>
            <v-chip :color="trafficSummary.rate_limit_events ? 'warning' : 'default'" variant="tonal">
              {{ t('training_workspace.manager.traffic.rateLimit', '限流 {value} 次', { value: trafficSummary.rate_limit_events }) }}
            </v-chip>
            <v-chip :color="trafficSummary.abnormal_disconnects ? 'error' : 'default'" variant="tonal">
              {{ t('training_workspace.manager.traffic.disconnects', '异常断连 {value} 次', { value: trafficSummary.abnormal_disconnects }) }}
            </v-chip>
            <v-chip variant="tonal">{{ t('training_workspace.manager.traffic.backpressure', '背压 {value}', { value: formatDuration(trafficSummary.backpressure_milliseconds) }) }}</v-chip>
            <v-chip variant="tonal">{{ t('training_workspace.manager.traffic.windows', '统计窗口 {value} 个', { value: trafficSummary.window_count }) }}</v-chip>
          </div>
          <v-alert v-else type="info" variant="tonal">{{ t('training_workspace.manager.traffic.empty', '暂无流量用量。') }}</v-alert>

      </div>
      <div v-else-if="panel === 'runtime' && workspace" class="sm-detail-panel__body">
          <WorkspaceRuntimeStatus :workspace="workspace" :now-ms="nowMs" />

      </div>
    </section>
  </component>
</template>

<style scoped>
.workspace-manager__detail-heading { min-width: 0; }
.workspace-manager__operations-table-wrapper { overflow-x: auto; max-width: 100%; }
.workspace-manager__operations-table { min-width: 480px; }
.workspace-manager__operations-table :deep(table) { table-layout: fixed; width: 100%; min-width: 480px; }
.workspace-manager__operations-table :deep(th:nth-child(1)),
.workspace-manager__operations-table :deep(td:nth-child(1)) { width: 98px; min-width: 98px; }
.workspace-manager__operations-table :deep(th:nth-child(2)),
.workspace-manager__operations-table :deep(td:nth-child(2)) { width: 112px; min-width: 112px; }
.workspace-manager__operations-table :deep(th:nth-child(3)),
.workspace-manager__operations-table :deep(td:nth-child(3)) { width: 170px; min-width: 170px; }
.workspace-manager__operations-table :deep(th:nth-child(4)),
.workspace-manager__operations-table :deep(td:nth-child(4)) { width: 100px; min-width: 100px; }
.workspace-manager__operations-table :deep(td) { white-space: normal; overflow-wrap: anywhere; }
.workspace-manager__operation-state { flex: 0 0 auto; white-space: nowrap; }
.operation-result-cell { min-width: 170px; }
.traffic-summary { min-height: 40px; }
.workspace-manager__detail-drawer { border-inline-start: 1px solid rgb(var(--v-theme-outline-variant)); }

@media (max-width: 767px) {
  .workspace-manager__operations-table { min-width: 0; }
  .workspace-manager__operations-table :deep(.v-table__wrapper) { overflow-x: hidden; }
  .workspace-manager__operations-table :deep(table) { display: block; width: 100%; min-width: 0; table-layout: auto; }
  .workspace-manager__operations-table :deep(thead) { display: none; }
  .workspace-manager__operations-table :deep(tbody) { display: block; }
  .workspace-manager__operations-table :deep(tr) {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 10px 8px;
    padding: 12px 0;
    border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
  }
  .workspace-manager__operations-table :deep(td) {
    display: block;
    width: auto !important;
    min-width: 0 !important;
    padding: 0 !important;
    overflow-wrap: anywhere;
  }
  .workspace-manager__operations-table :deep(td:nth-child(1)) { grid-column: 1; }
  .workspace-manager__operations-table :deep(td:nth-child(2)) { grid-column: 2; justify-self: end; }
  .workspace-manager__operations-table :deep(td:nth-child(3)) { grid-column: 1 / -1; }
  .workspace-manager__operations-table :deep(td:nth-child(4)) {
    grid-column: 1 / -1;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 4px;
    color: rgba(var(--v-theme-on-surface), .66);
  }
}
</style>
