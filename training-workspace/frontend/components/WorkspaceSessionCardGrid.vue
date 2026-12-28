<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import type { SessionRow, WorkspaceTelemetryItem } from '../types/workspaceSession.ts'
import type { useWorkspaceSessionPresentation } from '../composables/useWorkspaceSessionPresentation.ts'
import type { WorkspaceSessionAction } from './WorkspaceSessionTable.vue'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import { isStartable, storageAllowsStart, isStoppable, isDeletable, canEditPolicy, canResizeWorkspace } from '../composables/workspaceSessionCapabilities.ts'

const props = defineProps<{
  items: SessionRow[]
  loading: boolean
  canWrite: boolean
  presentation: ReturnType<typeof useWorkspaceSessionPresentation>
  telemetryMap: Record<string, WorkspaceTelemetryItem>
  operatingIds?: Set<string>
  hasActiveFilters?: boolean
}>()

const emit = defineEmits<{
  (event: 'resetFilters'): void
  (event: 'action', value: WorkspaceSessionAction, workspace: SessionRow): void
}>()

const { t } = useWorkspaceI18n()

function isOperating(id: string): boolean {
  return Boolean(props.operatingIds?.has(id))
}

function isAttentionState(state: string): boolean {
  return state === 'failed' || state === 'error' || state === 'expired'
}

function isRunningLike(state: string): boolean {
  return ['running', 'idle', 'starting'].includes(state)
}

function telemetryFor(item: SessionRow): WorkspaceTelemetryItem | null {
  return props.telemetryMap[item.id] || null
}

function storageUsedBytes(item: SessionRow): number {
  return telemetryFor(item)?.storage_used_bytes ?? item.storage_logical_bytes ?? 0
}

function storageQuotaBytes(item: SessionRow): number {
  return telemetryFor(item)?.storage_quota_bytes ?? item.disk_quota_bytes ?? 0
}

function storagePercent(item: SessionRow): number | null {
  const fromTelemetry = telemetryFor(item)?.storage_percent
  if (fromTelemetry !== null && fromTelemetry !== undefined) return fromTelemetry
  const quota = storageQuotaBytes(item)
  if (quota <= 0) return null
  return Math.round(Math.min(100, (storageUsedBytes(item) / quota) * 100) * 10) / 10
}

function metricBarColor(percent: number | null, status?: string): string {
  if (status === 'over_limit' || (percent !== null && percent >= 90)) return 'error'
  if (status === 'warning' || (percent !== null && percent >= 75)) return 'warning'
  return 'primary'
}

function cpuLabel(item: SessionRow): string {
  const tel = telemetryFor(item)
  if (tel?.cpu_percent !== null && tel?.cpu_percent !== undefined) {
    return `${tel.cpu_percent.toFixed(1)}%`
  }
  if (!isRunningLike(item.state)) {
    return item.state === 'stopped'
      ? t('training_workspace.manager.telemetry.stopped', '已停止')
      : t('training_workspace.manager.telemetry.notRunning', '未运行')
  }
  if (tel?.cpu_limit_millicores) {
    const cores = (tel.cpu_limit_millicores / 1000).toFixed(tel.cpu_limit_millicores % 1000 === 0 ? 0 : 1)
    return t('training_workspace.manager.telemetry.cores', '{value} 核', { value: cores })
  }
  return t('training_workspace.manager.telemetry.notCollected', '未采集')
}

function memoryLabel(item: SessionRow): string {
  const tel = telemetryFor(item)
  if (tel?.memory_used_bytes !== null && tel?.memory_used_bytes !== undefined && tel.memory_limit_bytes) {
    const pct = tel.memory_percent !== null ? ` (${tel.memory_percent.toFixed(0)}%)` : ''
    return `${props.presentation.formatBytes(tel.memory_used_bytes)} / ${props.presentation.formatBytes(tel.memory_limit_bytes)}${pct}`
  }
  if (tel?.memory_percent !== null && tel?.memory_percent !== undefined) {
    return `${tel.memory_percent.toFixed(1)}%`
  }
  if (!isRunningLike(item.state)) {
    return item.state === 'stopped'
      ? t('training_workspace.manager.telemetry.stopped', '已停止')
      : t('training_workspace.manager.telemetry.notRunning', '未运行')
  }
  if (tel?.memory_limit_bytes) return props.presentation.formatBytes(tel.memory_limit_bytes)
  return t('training_workspace.manager.telemetry.notCollected', '未采集')
}

function hasGpu(item: SessionRow): boolean {
  const tel = telemetryFor(item)
  if (!tel) return false
  return tel.gpu_percent !== null || (tel.gpu_count !== null && tel.gpu_count > 0) || tel.gpu_memory_total_bytes !== null
}

function gpuLabel(item: SessionRow): string {
  const tel = telemetryFor(item)
  if (!tel) return t('training_workspace.manager.telemetry.notCollected', '未采集')
  const parts: string[] = []
  if (tel.gpu_percent !== null) parts.push(`${tel.gpu_percent.toFixed(0)}%`)
  if (tel.gpu_memory_used_bytes !== null && tel.gpu_memory_total_bytes !== null) {
    parts.push(`${props.presentation.formatBytes(tel.gpu_memory_used_bytes)} / ${props.presentation.formatBytes(tel.gpu_memory_total_bytes)}`)
  }
  return parts.join(' · ') || t('training_workspace.manager.telemetry.notCollected', '未采集')
}

function isGeneratedPrivateSession(item: SessionRow): boolean {
  const base = `private-editor-${item.owner_user_id}`
  return item.resource_class === 'private-editor-default'
    && (item.name === base || item.name.startsWith(`${base}-`))
}

function hasWriteMenuItems(item: SessionRow): boolean {
  return props.canWrite && (
    isStartable(item)
    || isStoppable(item)
    || canEditPolicy(item)
    || canResizeWorkspace(item)
  )
}
</script>

<template>
  <div v-if="!items.length" class="workspace-cards__empty">
    <v-card variant="outlined" class="workspace-cards__empty-card">
      <StateIllustration name="no-search-results" :width="128" />
      <div class="text-body-2 text-medium-emphasis">
        {{ t('training_workspace.manager.table.noResults', '没有匹配的编辑会话。') }}
      </div>
      <v-btn
        v-if="hasActiveFilters"
        variant="tonal"
        color="primary"
        size="small"
        class="mt-3"
        prepend-icon="mdi-filter-remove"
        @click="emit('resetFilters')"
      >
        {{ t('training_workspace.manager.resetFiltersAction', '清除筛选条件') }}
      </v-btn>
    </v-card>
  </div>

  <div v-else class="workspace-cards__grid">
    <v-card
      v-for="item in items"
      :key="item.id"
      variant="outlined"
      class="workspace-card"
    >
      <div class="workspace-card__header">
        <div class="workspace-card__identity">
          <v-avatar size="32" color="primary" variant="tonal" class="workspace-card__avatar">
            {{ presentation.ownerInitials(presentation.ownerName(item)) }}
          </v-avatar>
          <div class="workspace-card__owner">
            <div class="workspace-card__project" :title="item.project_name">{{ item.project_name }}</div>
            <div class="workspace-card__owner-line text-caption text-medium-emphasis" :title="`${presentation.ownerName(item)} · ${presentation.ownerEmail(item)}`">
              {{ presentation.ownerName(item) }} · {{ presentation.ownerEmail(item) }}
            </div>
          </div>
        </div>
        <div class="workspace-card__header-right">
          <v-chip
            size="x-small"
            :color="presentation.stateColor(item.state)"
            variant="tonal"
            class="workspace-card__state-chip"
            :class="{ 'workspace-card__state-chip--interactive': isAttentionState(item.state) }"
            :title="isAttentionState(item.state) ? t('training_workspace.manager.inspectFailedHint', '点击查看失败诊断') : presentation.stateLabel(item.state)"
            @click="isAttentionState(item.state) ? emit('action', 'diagnostics', item) : undefined"
          >
            <span class="workspace-card__state-dot" :style="{ backgroundColor: presentation.stateDotColor(item.state) }" />
            <span>{{ presentation.stateLabel(item.state) }}</span>
            <v-icon v-if="isAttentionState(item.state)" icon="mdi-chevron-right" size="12" class="ms-1" />
          </v-chip>
          <v-menu location="bottom end">
            <template #activator="{ props: menuProps }">
              <v-btn
                icon="mdi-dots-vertical"
                size="x-small"
                variant="text"
                class="workspace-card__icon-btn"
                :aria-label="t('training_workspace.manager.actions.more', '更多操作')"
                :title="t('training_workspace.manager.actions.more', '更多操作')"
                v-bind="menuProps"
              />
            </template>
            <v-list density="compact" nav role="menu">
              <v-list-item role="menuitem" v-if="canWrite && isStartable(item)" prepend-icon="mdi-play-outline" :disabled="!storageAllowsStart(item) || isOperating(item.id)" @click="emit('action', 'start', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.start', '启动') }}</v-list-item-title>
              </v-list-item>
              <v-list-item role="menuitem" v-if="canWrite && isStoppable(item)" prepend-icon="mdi-stop-circle-outline" :disabled="isOperating(item.id)" @click="emit('action', 'stop', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.stopSession', '终止会话') }}</v-list-item-title>
              </v-list-item>
              <v-list-item role="menuitem" v-if="canWrite && canEditPolicy(item)" prepend-icon="mdi-tune" @click="emit('action', 'policy', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.policy', '调整策略') }}</v-list-item-title>
              </v-list-item>
              <v-list-item role="menuitem" v-if="canWrite && canResizeWorkspace(item)" prepend-icon="mdi-harddisk" @click="emit('action', 'resize', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.resize', '调整存储') }}</v-list-item-title>
              </v-list-item>
              <v-divider v-if="hasWriteMenuItems(item)" class="my-1" />
              <v-list-item role="menuitem" prepend-icon="mdi-monitor" @click="emit('action', 'runtime', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.runtime', '运行状态') }}</v-list-item-title>
              </v-list-item>
              <v-list-item role="menuitem" prepend-icon="mdi-chart-line" @click="emit('action', 'traffic', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.traffic', '流量') }}</v-list-item-title>
              </v-list-item>
              <v-list-item role="menuitem" prepend-icon="mdi-history" @click="emit('action', 'operations', item)">
                <v-list-item-title>{{ t('training_workspace.manager.actions.operations', '记录') }}</v-list-item-title>
              </v-list-item>
            </v-list>
          </v-menu>
        </div>
      </div>

      <div class="workspace-card__meta text-caption text-medium-emphasis">
        <span class="workspace-card__meta-item workspace-card__meta-environment" :title="[presentation.templateName(item.runtime_template_version_id), item.name].filter(Boolean).join(' · ')">
          <v-icon icon="mdi-code-tags" size="14" class="text-primary workspace-card__meta-icon" />
          <span class="workspace-card__meta-text">
            {{ presentation.templateName(item.runtime_template_version_id) }}<span v-if="item.name && !isGeneratedPrivateSession(item)" class="workspace-card__meta-session"> · {{ item.name }}</span>
          </span>
          <span v-if="isGeneratedPrivateSession(item)" class="workspace-card__meta-hidden-name"> · {{ item.name }}</span>
        </span>
        <span class="workspace-card__meta-item" :title="`${presentation.runtimePoolLabel(item)} (${presentation.runtimePlacementLabel(item)})`">
          <v-icon icon="mdi-server-outline" size="14" class="workspace-card__meta-icon" />
          <span class="workspace-card__meta-pool workspace-card__meta-text">{{ presentation.runtimePoolLabel(item) }}</span>
          <span class="workspace-card__meta-placement" :class="item.runtime_placement_available ? 'text-success' : ''">
            ({{ presentation.runtimePlacementLabel(item) }})
          </span>
        </span>
      </div>

      <div class="workspace-card__metrics">
        <div class="workspace-card__metric">
          <div class="workspace-card__metric-row">
            <span class="workspace-card__metric-label">
              <v-icon icon="mdi-cpu-64-bit" size="14" />
              {{ t('training_workspace.manager.telemetry.cpu', 'CPU') }}
            </span>
            <span class="workspace-card__metric-value">{{ cpuLabel(item) }}</span>
          </div>
          <v-progress-linear
            :model-value="telemetryFor(item)?.cpu_percent ?? 0"
            :color="metricBarColor(telemetryFor(item)?.cpu_percent ?? null)"
            height="5"
            rounded
            bg-opacity="0.12"
          />
        </div>

        <div class="workspace-card__metric">
          <div class="workspace-card__metric-row">
            <span class="workspace-card__metric-label">
              <v-icon icon="mdi-memory" size="14" />
              {{ t('training_workspace.manager.telemetry.memory', '内存') }}
            </span>
            <span class="workspace-card__metric-value">{{ memoryLabel(item) }}</span>
          </div>
          <v-progress-linear
            :model-value="telemetryFor(item)?.memory_percent ?? 0"
            :color="metricBarColor(telemetryFor(item)?.memory_percent ?? null)"
            height="5"
            rounded
            bg-opacity="0.12"
          />
        </div>

        <div class="workspace-card__metric">
          <div class="workspace-card__metric-row">
            <span class="workspace-card__metric-label">
              <v-icon icon="mdi-harddisk" size="14" />
              {{ t('training_workspace.manager.telemetry.storage', '存储') }}
            </span>
            <span class="workspace-card__metric-value">
              {{ presentation.formatBytes(storageUsedBytes(item)) }} / {{ presentation.formatBytes(storageQuotaBytes(item)) }}
              <template v-if="storagePercent(item) !== null"> ({{ storagePercent(item) }}%)</template>
            </span>
          </div>
          <v-progress-linear
            :model-value="storagePercent(item) ?? 0"
            :color="metricBarColor(storagePercent(item), telemetryFor(item)?.storage_status || item.storage_status)"
            height="5"
            rounded
            bg-opacity="0.12"
          />
        </div>

        <div v-if="hasGpu(item)" class="workspace-card__metric">
          <div class="workspace-card__metric-row">
            <span class="workspace-card__metric-label">
              <v-icon icon="mdi-expansion-card" size="14" />
              {{ t('training_workspace.manager.telemetry.gpu', 'GPU') }}
            </span>
            <span class="workspace-card__metric-value">{{ gpuLabel(item) }}</span>
          </div>
          <v-progress-linear
            :model-value="telemetryFor(item)?.gpu_percent ?? 0"
            :color="metricBarColor(telemetryFor(item)?.gpu_percent ?? null)"
            height="5"
            rounded
            bg-opacity="0.12"
          />
        </div>

        <div class="workspace-card__network-row text-caption">
          <span class="workspace-card__metric-label">
            <v-icon icon="mdi-swap-vertical" size="14" />
            {{ t('training_workspace.manager.telemetry.network', '网络') }}
          </span>
          <span v-if="telemetryFor(item)?.network_ingress_bytes != null && telemetryFor(item)?.network_egress_bytes != null && telemetryFor(item)?.network_peak_connections != null" class="workspace-card__network-values">
            <span>↓ {{ presentation.formatBytes(telemetryFor(item)?.network_ingress_bytes ?? 0) }}</span>
            <span>↑ {{ presentation.formatBytes(telemetryFor(item)?.network_egress_bytes ?? 0) }}</span>
            <span class="text-medium-emphasis">
              {{ t('training_workspace.manager.telemetry.connections', '{count} 连接', { count: telemetryFor(item)?.network_peak_connections ?? 0 }) }}
            </span>
          </span>
          <span v-else class="text-medium-emphasis">{{ t('training_workspace.manager.telemetry.notCollected', '未采集') }}</span>
        </div>
      </div>

      <div class="workspace-card__footer">
        <div class="text-caption text-medium-emphasis workspace-card__footer-time">
          {{ presentation.formatRelativeTime(presentation.latestActivity(item)) }} · {{ presentation.formatRuntimeDuration(item) }}
        </div>
        <div class="workspace-card__footer-actions">
          <v-btn
            v-if="canWrite && isStoppable(item)"
            size="x-small"
            variant="tonal"
            color="error"
            prepend-icon="mdi-stop-circle-outline"
            class="workspace-card__primary-btn"
            :loading="isOperating(item.id)"
            :disabled="isOperating(item.id)"
            @click="emit('action', 'stop', item)"
          >
            {{ t('training_workspace.manager.actions.stop', '停止') }}
          </v-btn>
          <v-btn
            v-else-if="canWrite && isStartable(item)"
            size="x-small"
            variant="tonal"
            color="primary"
            prepend-icon="mdi-play-outline"
            class="workspace-card__primary-btn"
            :loading="isOperating(item.id)"
            :disabled="isOperating(item.id) || !storageAllowsStart(item)"
            @click="emit('action', 'start', item)"
          >
            {{ t('training_workspace.manager.actions.start', '启动') }}
          </v-btn>
          <v-btn
            icon="mdi-stethoscope"
            size="x-small"
            variant="text"
            color="primary"
            class="workspace-card__icon-btn"
            :aria-label="t('training_workspace.manager.actions.diagnostics', '查看诊断')"
            :title="t('training_workspace.manager.actions.diagnostics', '查看诊断')"
            @click="emit('action', 'diagnostics', item)"
          />
          <v-btn
            v-if="canWrite && isDeletable(item)"
            icon="mdi-delete-outline"
            size="x-small"
            variant="text"
            color="error"
            class="workspace-card__icon-btn"
            :disabled="isOperating(item.id)"
            :aria-label="t('training_workspace.manager.actions.reclaim', '回收编辑会话')"
            :title="t('training_workspace.manager.actions.reclaim', '回收编辑会话')"
            @click="emit('action', 'delete', item)"
          />
        </div>
      </div>
    </v-card>
  </div>
</template>

<style scoped>
.workspace-cards__empty-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 16px;
  text-align: center;
}
.workspace-cards__grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 350px), 1fr));
  gap: 16px;
}
.workspace-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px 16px;
  transition: none;
}
.workspace-card:hover {
  border-color: rgba(var(--v-theme-primary), .36);
}
.workspace-card__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}
.workspace-card__identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-inline-size: 0;
  flex: 1;
}
.workspace-card__avatar {
  flex: 0 0 auto;
  font-size: .76rem;
  font-weight: 600;
}
.workspace-card__owner {
  min-inline-size: 0;
  flex: 1;
}
.workspace-card__project,
.workspace-card__owner-line,
.workspace-card__meta-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.workspace-card__project {
  font-size: .92rem;
  font-weight: 600;
  line-height: 1.3;
}
.workspace-card__header-right {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: 0 0 auto;
}
.workspace-card__state-chip--interactive {
  cursor: pointer;
}
.workspace-card__state-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  margin-inline-end: 5px;
}
.workspace-card__meta {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 8px;
  padding-bottom: 10px;
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), .08);
}
.workspace-card__meta-item {
  display: flex;
  align-items: center;
  gap: 4px;
  min-inline-size: 0;
  overflow: hidden;
}
.workspace-card__meta-text {
  min-inline-size: 0;
}
.workspace-card__meta-icon,
.workspace-card__meta-placement {
  flex: 0 0 auto;
  white-space: nowrap;
}
.workspace-card__meta-hidden-name {
  position: absolute;
  inline-size: 1px;
  block-size: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
.workspace-card__metrics {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.workspace-card__metric {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.workspace-card__metric-row,
.workspace-card__network-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: .78rem;
}
.workspace-card__metric-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: rgba(var(--v-theme-on-surface), .68);
  flex: 0 0 auto;
}
.workspace-card__metric-value,
.workspace-card__network-values {
  font-variant-numeric: tabular-nums;
  font-weight: 500;
  text-align: end;
}
.workspace-card__network-row {
  padding-top: 4px;
  border-top: 1px dashed rgba(var(--v-theme-on-surface), .08);
}
.workspace-card__network-values {
  display: inline-flex;
  align-items: center;
  gap: 10px;
}
.workspace-card__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: auto;
  padding-top: 10px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), .08);
}
.workspace-card__footer-time {
  font-variant-numeric: tabular-nums;
  min-inline-size: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.workspace-card__footer-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: 0 0 auto;
}
.workspace-card__primary-btn {
  height: 26px !important;
  min-height: 26px !important;
  min-width: 60px !important;
  padding-inline: 8px !important;
  border-radius: 6px !important;
  font-size: 12px !important;
  font-weight: 500 !important;
  letter-spacing: 0 !important;
  text-transform: none !important;
}
.workspace-card__icon-btn {
  width: 28px !important;
  min-width: 28px !important;
  height: 28px !important;
  border-radius: 6px !important;
}
:deep(.v-card--variant-outlined) { background: rgb(var(--v-theme-surface)); }
</style>
