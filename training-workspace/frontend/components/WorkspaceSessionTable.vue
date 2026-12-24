<script setup lang="ts">
import { computed } from 'vue'
import type { SessionRow } from '../types/workspaceSession.ts'
import type { useWorkspaceSessionPresentation } from '../composables/useWorkspaceSessionPresentation.ts'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import { isStartable, storageAllowsStart, isStoppable, isDeletable, canEditPolicy, canResizeWorkspace } from '../composables/workspaceSessionCapabilities.ts'

export type WorkspaceSessionAction = 'diagnostics' | 'start' | 'stop' | 'policy' | 'resize' | 'runtime' | 'traffic' | 'operations' | 'delete'
defineProps<{
  items: SessionRow[]
  loading: boolean
  canWrite: boolean
  compactMobile: boolean
  tablet: boolean
  page: number
  itemsPerPage: number
  presentation: ReturnType<typeof useWorkspaceSessionPresentation>
}>()
const emit = defineEmits<{
  (event: 'update:page', value: number): void
  (event: 'update:pageSize', value: number): void
  (event: 'refresh'): void
  (event: 'action', value: WorkspaceSessionAction, workspace: SessionRow): void
}>()
const { t } = useWorkspaceI18n()
const headers = computed(() => [
  { title: t('training_workspace.manager.table.user', '用户'), key: 'user', sortable: false },
  { title: t('training_workspace.manager.table.project', '项目'), key: 'project_name', sortable: false },
  { title: t('training_workspace.manager.table.editor', '编辑器'), key: 'editor', sortable: false },
  { title: t('training_workspace.manager.table.state', '状态'), key: 'state', sortable: false },
  { title: t('training_workspace.manager.table.recentActivity', '最近活动'), key: 'recent_activity', sortable: false },
  { title: t('training_workspace.manager.table.runtimeDuration', '运行时'), key: 'runtime_duration', sortable: false },
  { title: t('training_workspace.manager.table.node', '节点 / 运行池'), key: 'node', sortable: false },
  { title: t('training_workspace.manager.table.actions', '操作'), key: 'actions', sortable: false },
])
</script>

<template>
    <v-card variant="outlined" class="workspace-manager__table-card">
      <v-card-title v-if="compactMobile" class="workspace-manager__mobile-list-title">
        <span>{{ t('training_workspace.manager.list.title', '会话列表') }}</span>
        <span class="text-body-2 text-medium-emphasis">{{ t('training_workspace.manager.list.count', '共 {count} 个会话', { count: items.length }) }}</span>
        <v-spacer />
        <v-btn icon="mdi-refresh" size="small" variant="outlined" :loading="loading" :aria-label="t('training_workspace.manager.actions.refresh', '刷新')" @click="emit('refresh')" />
      </v-card-title>
      <v-data-table
        :page="page"
        @update:page="emit('update:page', $event)"
        :items="items"
        :headers="headers"
        item-value="id"
        :loading="loading"
        :items-per-page="itemsPerPage"
        @update:items-per-page="emit('update:pageSize', $event)"
        :items-per-page-options="[10, 15, 20]"
        density="compact"
        class="workspace-manager__table sm-list-table sm-list-table--page"
      >
        <template #no-data>
          <div class="pa-4 text-medium-emphasis">{{ t('training_workspace.manager.table.noResults', '没有匹配的编辑会话。') }}</div>
        </template>
        <template #[`item.user`]="{ item }">
          <div class="d-flex align-center ga-2 workspace-manager__user-cell">
            <v-avatar size="30" color="primary" variant="tonal">
              {{ presentation.ownerInitials(presentation.ownerName(item)) }}
            </v-avatar>
            <div class="workspace-manager__user">
              <div class="workspace-manager__user-name">{{ presentation.ownerName(item) }}</div>
              <div class="workspace-manager__user-email" :title="presentation.ownerEmail(item)">{{ presentation.ownerEmail(item) }}</div>
            </div>
          </div>
        </template>
        <template #[`item.project_name`]="{ item }">
          <div class="workspace-manager__project-cell" :title="item.project_name">{{ item.project_name }}</div>
        </template>
        <template #[`item.editor`]="{ item }">
          <div class="d-flex align-center ga-2 workspace-manager__editor-cell">
            <v-icon size="small" icon="mdi-code-tags" class="text-primary" />
            <div>
              <div class="workspace-manager__editor-name" :title="presentation.templateName(item.runtime_template_version_id)">{{ presentation.templateName(item.runtime_template_version_id) }}</div>
              <div v-if="item.storage_recovery_mode === true" class="text-caption text-warning">{{ t('training_workspace.environment.recoveryMode', '文件恢复模式') }}</div>
              <div v-else-if="item.environment_managed === true" class="text-caption text-medium-emphasis">{{ t('training_workspace.environment.globalManaged', '由全局环境设置管理') }}</div>
              <div class="text-caption text-medium-emphasis workspace-manager__workspace-name" :title="item.name || t('training_workspace.manager.workspaceFallback', '编辑会话')">
                {{ item.name || t('training_workspace.manager.workspaceFallback', '编辑会话') }}
              </div>
            </div>
          </div>
        </template>
        <template #[`item.state`]="{ item }">
          <v-chip size="small" :color="presentation.stateColor(item.state)" variant="tonal" class="workspace-manager__state-chip" :title="presentation.stateLabel(item.state)" :aria-label="presentation.stateLabel(item.state)">
            <span class="workspace-manager__state-dot" :style="{ backgroundColor: presentation.stateDotColor(item.state) }" />
            <span class="workspace-manager__state-label">{{ presentation.stateLabel(item.state) }}</span>
          </v-chip>
        </template>
        <template #[`item.recent_activity`]="{ item }">
          <div class="workspace-manager__time-cell">
            <div>{{ presentation.formatRelativeTime(presentation.latestActivity(item)) }}</div>
            <div class="text-caption text-medium-emphasis">{{ presentation.formatTime(presentation.latestActivity(item)) }}</div>
          </div>
        </template>
        <template #[`item.runtime_duration`]="{ item }">
          {{ presentation.formatRuntimeDuration(item) }}
        </template>
        <template #[`item.node`]="{ item }">
          <div class="workspace-manager__node-cell">
            <div class="workspace-manager__pool-name" :title="presentation.runtimePoolLabel(item)">{{ presentation.runtimePoolLabel(item) }}</div>
            <div class="text-caption text-medium-emphasis">{{ presentation.runtimePlacementLabel(item) }}</div>
          </div>
        </template>
        <template #[`item.actions`]="{ item }">
          <div class="workspace-manager__actions-cell sm-row-actions">
            <v-btn
              icon="mdi-information-outline" size="small" variant="text" color="primary"
              :aria-label="t('training_workspace.manager.actions.diagnostics', '查看诊断')"
              :title="t('training_workspace.manager.actions.diagnostics', '查看诊断')"
              @click="emit('action', 'diagnostics', item)"
            />
            <v-btn
              v-if="canWrite && isDeletable(item)"
              icon="mdi-recycle" size="small" variant="text" color="error"
              :aria-label="t('training_workspace.manager.actions.reclaim', '回收编辑会话')"
              :title="t('training_workspace.manager.actions.reclaim', '回收编辑会话')"
              @click="emit('action', 'delete', item)"
            />
            <v-menu location="end">
              <template #activator="{ props: menuProps }">
                <v-btn
                  icon="mdi-dots-vertical"
                  size="small"
                  variant="text"
                  :aria-label="t('training_workspace.manager.actions.more', '更多操作')"
                  :title="t('training_workspace.manager.actions.more', '更多操作')"
                  v-bind="menuProps"
                />
              </template>
              <v-list density="compact" nav role="menu">
                <v-list-item role="menuitem" v-if="canWrite && isStartable(item)" :disabled="!storageAllowsStart(item)" @click="emit('action', 'start', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.start', '启动') }}</v-list-item-title>
                </v-list-item>
                <v-list-item role="menuitem" v-if="canWrite && isStoppable(item)" @click="emit('action', 'stop', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.stopSession', '终止会话') }}</v-list-item-title>
                </v-list-item>
                <v-list-item role="menuitem" v-if="canWrite && canEditPolicy(item)" @click="emit('action', 'policy', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.policy', '调整策略') }}</v-list-item-title>
                </v-list-item>
                <v-list-item role="menuitem" v-if="canWrite && canResizeWorkspace(item)" @click="emit('action', 'resize', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.resize', '调整存储') }}</v-list-item-title>
                </v-list-item>
                <v-list-item role="menuitem" @click="emit('action', 'runtime', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.runtime', '运行状态') }}</v-list-item-title>
                </v-list-item>
                <v-list-item role="menuitem" @click="emit('action', 'traffic', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.traffic', '流量') }}</v-list-item-title>
                </v-list-item>
                <v-list-item role="menuitem" @click="emit('action', 'operations', item)">
                  <v-list-item-title>{{ t('training_workspace.manager.actions.operations', '记录') }}</v-list-item-title>
                </v-list-item>
              </v-list>
            </v-menu>
          </div>
        </template>
      </v-data-table>
    </v-card>
</template>

<style scoped>
.workspace-manager__table-card { overflow: hidden; }
.workspace-manager__table :deep(.v-table__wrapper) { overflow-x: auto; }
.workspace-manager__table :deep(table) { width: 100%; min-width: 1160px; table-layout: fixed; }
.workspace-manager__table :deep(th) { white-space: nowrap; font-weight: 600; }
.workspace-manager__table :deep(th:nth-child(1)),
.workspace-manager__table :deep(td:nth-child(1)) { width: 145px; min-width: 145px; }
.workspace-manager__table :deep(th:nth-child(2)),
.workspace-manager__table :deep(td:nth-child(2)) { width: 115px; min-width: 115px; }
.workspace-manager__table :deep(th:nth-child(3)),
.workspace-manager__table :deep(td:nth-child(3)) { width: 231px; min-width: 231px; }
.workspace-manager__table :deep(th:nth-child(4)),
.workspace-manager__table :deep(td:nth-child(4)) { width: 140px; min-width: 140px; }
.workspace-manager__table :deep(th:nth-child(5)),
.workspace-manager__table :deep(td:nth-child(5)) { width: 130px; min-width: 130px; }
.workspace-manager__table :deep(th:nth-child(6)),
.workspace-manager__table :deep(td:nth-child(6)) { width: 85px; min-width: 85px; }
.workspace-manager__table :deep(th:nth-child(7)),
.workspace-manager__table :deep(td:nth-child(7)) { width: 130px; min-width: 130px; }
.workspace-manager__table :deep(th:nth-child(8)),
.workspace-manager__table :deep(td:nth-child(8)) { width: 184px; min-width: 184px; }
.workspace-manager__table :deep(td) { height: 68px; vertical-align: middle; }
.workspace-manager__user-cell { min-width: 0; }
.workspace-manager__user { min-width: 0; width: 122px; max-width: 122px; }
.workspace-manager__user-name,
.workspace-manager__user-email,
.workspace-manager__project-cell,
.workspace-manager__workspace-name,
.workspace-manager__pool-name {
  display: block;
  max-width: 100%;
  overflow: hidden !important;
  overflow-wrap: normal !important;
  text-overflow: ellipsis;
  white-space: nowrap !important;
  word-break: normal;
}
.workspace-manager__user-name { font-size: .88rem; line-height: 1.2; }
.workspace-manager__user-email { color: rgba(var(--v-theme-on-surface), .55); font-size: .74rem; line-height: 1.3; }
.workspace-manager__project-cell,
.workspace-manager__editor-cell,
.workspace-manager__node-cell,
.workspace-manager__time-cell { min-width: 0; }
.workspace-manager__editor-cell { width: 100%; overflow: hidden; }
.workspace-manager__editor-cell > div { flex: 1; min-width: 0; }
.workspace-manager__editor-cell :deep(.v-icon) { flex: 0 0 auto; }
.workspace-manager__editor-name { font-size: .86rem; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.workspace-manager__workspace-name { max-width: 150px; }
.workspace-manager__state-chip { white-space: nowrap; max-width: 100%; }
.workspace-manager__state-chip :deep(.v-chip__content) { min-width: 0; }
.workspace-manager__state-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.workspace-manager__state-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto; margin-inline-end: 5px; }
.workspace-manager__actions-cell { width: 100%; max-width: 100%; }
.workspace-manager__actions-cell :deep(.v-btn) { letter-spacing: 0; flex: 0 0 auto; }
.workspace-manager__mobile-list-title { display: flex; align-items: center; gap: 10px; }

@media (max-width: 600px) {
  .workspace-manager__table-card { border-radius: 12px; }
  .workspace-manager__table :deep(td) { height: 76px; }
  .workspace-manager__actions-cell { gap: 0; }
}
:deep(.v-card--variant-outlined) { background: rgb(var(--v-theme-surface)); }
</style>
