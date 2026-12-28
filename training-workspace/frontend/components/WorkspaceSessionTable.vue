<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed } from 'vue'
import type { SessionRow } from '../types/workspaceSession.ts'
import type { useWorkspaceSessionPresentation } from '../composables/useWorkspaceSessionPresentation.ts'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import { isStartable, storageAllowsStart, isStoppable, isDeletable, canEditPolicy, canResizeWorkspace } from '../composables/workspaceSessionCapabilities.ts'

export type WorkspaceSessionAction = 'diagnostics' | 'start' | 'stop' | 'policy' | 'resize' | 'runtime' | 'traffic' | 'operations' | 'delete'
const props = defineProps<{
  items: SessionRow[]
  loading: boolean
  canWrite: boolean
  compactMobile: boolean
  tablet: boolean
  page: number
  itemsPerPage: number
  presentation: ReturnType<typeof useWorkspaceSessionPresentation>
  operatingIds?: Set<string>
  hasActiveFilters?: boolean
  selectedIds?: string[]
}>()
const emit = defineEmits<{
  (event: 'update:page', value: number): void
  (event: 'update:pageSize', value: number): void
  (event: 'update:selectedIds', value: string[]): void
  (event: 'refresh'): void
  (event: 'resetFilters'): void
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

function handleSelectedIds(value: unknown) {
  if (!Array.isArray(value)) return
  emit('update:selectedIds', value.map(item => String(item)))
}

function isOperating(id: string): boolean {
  return Boolean(props.operatingIds?.has(id))
}

function isAttentionState(state: string): boolean {
  return state === 'failed' || state === 'error' || state === 'expired'
}

function isLiveState(state: string): boolean {
  return ['running', 'starting', 'provisioning', 'pending', 'queued', 'stopping'].includes(state)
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
  <v-card variant="outlined" class="workspace-manager__table-card">
    <v-card-title v-if="compactMobile" class="workspace-manager__mobile-list-title">
      <span>{{ t('training_workspace.manager.list.title', '会话列表') }}</span>
      <span class="text-body-2 text-medium-emphasis">{{ t('training_workspace.manager.list.count', '共 {count} 个会话', { count: items.length }) }}</span>
      <v-spacer />
      <v-btn icon="mdi-refresh" size="small" variant="outlined" :loading="loading" :aria-label="t('training_workspace.manager.actions.refresh', '刷新')" @click="emit('refresh')" />
    </v-card-title>
    <div
      class="workspace-manager__table-region"
      tabindex="0"
      role="region"
      :aria-label="t('training_workspace.manager.tableRegionAria', '工作区会话列表')"
    >
      <v-data-table
        :model-value="selectedIds || []"
        @update:model-value="handleSelectedIds"
        :show-select="canWrite"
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
        :class="{ 'workspace-manager__table--selectable': canWrite }"
      >
        <template #no-data>
          <div class="workspace-manager__no-data">
            <StateIllustration name="no-search-results" :width="128" class="mb-2" />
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
          </div>
        </template>
        <template #[`item.user`]="{ item }">
          <div class="d-flex align-center ga-2 workspace-manager__user-cell">
            <v-avatar size="30" color="primary" variant="tonal" class="workspace-manager__avatar">
              {{ presentation.ownerInitials(presentation.ownerName(item)) }}
            </v-avatar>
            <div class="workspace-manager__user">
              <div class="workspace-manager__user-name" :title="presentation.ownerName(item)">{{ presentation.ownerName(item) }}</div>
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
            <div class="workspace-manager__editor-meta">
              <div class="workspace-manager__editor-name" :title="presentation.templateName(item.runtime_template_version_id)">
                {{ presentation.templateName(item.runtime_template_version_id) }}
              </div>
              <div v-if="item.storage_recovery_mode === true" class="text-caption text-warning workspace-manager__editor-tag">
                {{ t('training_workspace.environment.recoveryMode', '文件恢复模式') }}
              </div>
              <div v-else-if="item.environment_managed === true" class="text-caption text-medium-emphasis workspace-manager__editor-tag">
                {{ t('training_workspace.environment.globalManaged', '由全局环境设置管理') }}
              </div>
              <div class="text-caption text-medium-emphasis workspace-manager__workspace-name" :title="item.name || t('training_workspace.manager.workspaceFallback', '编辑会话')">
                {{ item.name || t('training_workspace.manager.workspaceFallback', '编辑会话') }}
              </div>
            </div>
          </div>
        </template>
        <template #[`item.state`]="{ item }">
          <div class="workspace-manager__state-cell">
            <v-chip
              size="small"
              :color="presentation.stateColor(item.state)"
              variant="tonal"
              class="workspace-manager__state-chip"
              :class="{ 'workspace-manager__state-chip--interactive': isAttentionState(item.state) }"
              :title="isAttentionState(item.state) ? t('training_workspace.manager.inspectFailedHint', '点击查看失败诊断') : presentation.stateLabel(item.state)"
              :aria-label="presentation.stateLabel(item.state)"
              @click="isAttentionState(item.state) ? emit('action', 'diagnostics', item) : undefined"
            >
              <span
                class="workspace-manager__state-dot"
                :class="{ 'workspace-manager__state-dot--live': isLiveState(item.state) }"
                :style="{ backgroundColor: presentation.stateDotColor(item.state) }"
              />
              <span class="workspace-manager__state-label">{{ presentation.stateLabel(item.state) }}</span>
              <v-icon v-if="isAttentionState(item.state)" icon="mdi-chevron-right" size="14" class="ms-1" />
            </v-chip>
          </div>
        </template>
        <template #[`item.recent_activity`]="{ item }">
          <div class="workspace-manager__time-cell">
            <div class="workspace-manager__time-relative">{{ presentation.formatRelativeTime(presentation.latestActivity(item)) }}</div>
            <div class="text-caption text-medium-emphasis workspace-manager__time-exact">{{ presentation.formatTime(presentation.latestActivity(item)) }}</div>
          </div>
        </template>
        <template #[`item.runtime_duration`]="{ item }">
          <span class="workspace-manager__duration-cell">{{ presentation.formatRuntimeDuration(item) }}</span>
        </template>
        <template #[`item.node`]="{ item }">
          <div class="workspace-manager__node-cell">
            <div class="workspace-manager__pool-name" :title="presentation.runtimePoolLabel(item)">{{ presentation.runtimePoolLabel(item) }}</div>
            <div
              class="text-caption workspace-manager__placement-label"
              :class="item.runtime_placement_available ? 'text-success' : 'text-medium-emphasis'"
            >
              {{ presentation.runtimePlacementLabel(item) }}
            </div>
          </div>
        </template>
        <template #[`item.actions`]="{ item }">
          <div class="workspace-manager__actions-grid">
            <div class="workspace-manager__action-slot workspace-manager__action-slot--primary">
              <v-btn
                v-if="canWrite && isStoppable(item)"
                size="x-small"
                variant="tonal"
                color="error"
                prepend-icon="mdi-stop-circle-outline"
                class="workspace-manager__primary-action"
                :loading="isOperating(item.id)"
                :disabled="isOperating(item.id)"
                :title="t('training_workspace.manager.actions.stopSession', '终止会话')"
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
                class="workspace-manager__primary-action"
                :loading="isOperating(item.id)"
                :disabled="isOperating(item.id) || !storageAllowsStart(item)"
                :title="!storageAllowsStart(item) ? t('training_workspace.manager.storageOverLimitStartHint', '存储已超限，暂不可启动') : t('training_workspace.manager.actions.start', '启动')"
                @click="emit('action', 'start', item)"
              >
                {{ t('training_workspace.manager.actions.start', '启动') }}
              </v-btn>
            </div>
            <div class="workspace-manager__action-slot">
              <v-btn
                icon="mdi-stethoscope"
                size="x-small"
                variant="text"
                color="primary"
                class="workspace-manager__icon-action"
                :aria-label="t('training_workspace.manager.actions.diagnostics', '查看诊断')"
                :title="t('training_workspace.manager.actions.diagnostics', '查看诊断')"
                @click="emit('action', 'diagnostics', item)"
              />
            </div>
            <div class="workspace-manager__action-slot">
              <v-btn
                v-if="canWrite && isDeletable(item)"
                icon="mdi-delete-outline"
                size="x-small"
                variant="text"
                color="error"
                class="workspace-manager__icon-action"
                :disabled="isOperating(item.id)"
                :aria-label="t('training_workspace.manager.actions.reclaim', '回收编辑会话')"
                :title="t('training_workspace.manager.actions.reclaim', '回收编辑会话')"
                @click="emit('action', 'delete', item)"
              />
            </div>
            <div class="workspace-manager__action-slot">
              <v-menu location="bottom end">
                <template #activator="{ props: menuProps }">
                  <v-btn
                    icon="mdi-dots-vertical"
                    size="x-small"
                    variant="text"
                    class="workspace-manager__icon-action"
                    :aria-label="t('training_workspace.manager.actions.more', '更多操作')"
                    :title="t('training_workspace.manager.actions.more', '更多操作')"
                    v-bind="menuProps"
                  />
                </template>
                <v-list density="compact" nav role="menu">
                  <v-list-item
                    role="menuitem"
                    v-if="canWrite && isStartable(item)"
                    prepend-icon="mdi-play-outline"
                    :disabled="!storageAllowsStart(item) || isOperating(item.id)"
                    @click="emit('action', 'start', item)"
                  >
                    <v-list-item-title>{{ t('training_workspace.manager.actions.start', '启动') }}</v-list-item-title>
                  </v-list-item>
                  <v-list-item
                    role="menuitem"
                    v-if="canWrite && isStoppable(item)"
                    prepend-icon="mdi-stop-circle-outline"
                    :disabled="isOperating(item.id)"
                    @click="emit('action', 'stop', item)"
                  >
                    <v-list-item-title>{{ t('training_workspace.manager.actions.stopSession', '终止会话') }}</v-list-item-title>
                  </v-list-item>
                  <v-list-item
                    role="menuitem"
                    v-if="canWrite && canEditPolicy(item)"
                    prepend-icon="mdi-tune"
                    @click="emit('action', 'policy', item)"
                  >
                    <v-list-item-title>{{ t('training_workspace.manager.actions.policy', '调整策略') }}</v-list-item-title>
                  </v-list-item>
                  <v-list-item
                    role="menuitem"
                    v-if="canWrite && canResizeWorkspace(item)"
                    prepend-icon="mdi-harddisk"
                    @click="emit('action', 'resize', item)"
                  >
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
        </template>
      </v-data-table>
    </div>
  </v-card>
</template>

<style scoped>
.workspace-manager__table-card { overflow: hidden; }
.workspace-manager__table-region { outline: none; }
.workspace-manager__table-region:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: -2px; }
.workspace-manager__table.sm-list-table--page {
  block-size: auto;
  max-block-size: var(--sm-page-table-height, max(320px, calc(100dvh - 300px)));
}
.workspace-manager__table.sm-list-table--page :deep(> .v-table__wrapper) {
  flex: 0 1 auto;
}
.workspace-manager__table :deep(.v-table__wrapper) { overflow-x: auto; }
.workspace-manager__table :deep(table) { width: 100%; min-width: 1240px; table-layout: fixed; }
.workspace-manager__table :deep(th) { white-space: nowrap; font-weight: 600; color: rgba(var(--v-theme-on-surface), .74); }
.workspace-manager__table :deep(tbody tr) { transition: none; }
.workspace-manager__table :deep(tbody tr:hover) { background: rgba(var(--v-theme-primary), .04); }

/* 未启用勾选列（只读管理员）的 8 列比例 */
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(1)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(1)) { width: 15%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(2)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(2)) { width: 14%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(3)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(3)) { width: 16%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(4)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(4)) { width: 12%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(5)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(5)) { width: 13%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(6)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(6)) { width: 8%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(7)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(7)) { width: 9%; }
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(th:nth-child(8)),
.workspace-manager__table:not(.workspace-manager__table--selectable) :deep(td:nth-child(8)) { width: 13%; }

/* 启用勾选列（可写管理员）的 1 + 8 列比例 */
.workspace-manager__table--selectable :deep(th:nth-child(1)),
.workspace-manager__table--selectable :deep(td:nth-child(1)) { width: 44px; min-width: 44px; padding-inline: 8px !important; }
.workspace-manager__table--selectable :deep(th:nth-child(2)),
.workspace-manager__table--selectable :deep(td:nth-child(2)) { width: 14%; }
.workspace-manager__table--selectable :deep(th:nth-child(3)),
.workspace-manager__table--selectable :deep(td:nth-child(3)) { width: 13%; }
.workspace-manager__table--selectable :deep(th:nth-child(4)),
.workspace-manager__table--selectable :deep(td:nth-child(4)) { width: 15%; }
.workspace-manager__table--selectable :deep(th:nth-child(5)),
.workspace-manager__table--selectable :deep(td:nth-child(5)) { width: 12%; }
.workspace-manager__table--selectable :deep(th:nth-child(6)),
.workspace-manager__table--selectable :deep(td:nth-child(6)) { width: 12%; }
.workspace-manager__table--selectable :deep(th:nth-child(7)),
.workspace-manager__table--selectable :deep(td:nth-child(7)) { width: 8%; }
.workspace-manager__table--selectable :deep(th:nth-child(8)),
.workspace-manager__table--selectable :deep(td:nth-child(8)) { width: 9%; }
.workspace-manager__table--selectable :deep(th:nth-child(9)),
.workspace-manager__table--selectable :deep(td:nth-child(9)) { width: 184px; min-width: 184px; }

.workspace-manager__table :deep(td) { height: 68px; vertical-align: middle; }
.workspace-manager__no-data {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 16px;
  text-align: center;
}
.workspace-manager__avatar { flex: 0 0 auto; font-size: .76rem; font-weight: 600; }
.workspace-manager__user-cell { min-inline-size: 0; }
.workspace-manager__user { flex: 1; min-inline-size: 0; }
.workspace-manager__user-name,
.workspace-manager__user-email,
.workspace-manager__project-cell,
.workspace-manager__editor-name,
.workspace-manager__editor-tag,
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
.workspace-manager__user-name { font-size: .88rem; font-weight: 500; line-height: 1.25; }
.workspace-manager__user-email { color: rgba(var(--v-theme-on-surface), .58); font-size: .74rem; line-height: 1.3; }
.workspace-manager__project-cell { font-size: .88rem; font-weight: 500; min-inline-size: 0; }
.workspace-manager__editor-cell,
.workspace-manager__node-cell,
.workspace-manager__time-cell { min-inline-size: 0; }
.workspace-manager__editor-cell { width: 100%; overflow: hidden; }
.workspace-manager__editor-meta { flex: 1; min-inline-size: 0; }
.workspace-manager__editor-cell :deep(.v-icon) { flex: 0 0 auto; }
.workspace-manager__editor-name { font-size: .86rem; font-weight: 500; line-height: 1.3; }
.workspace-manager__state-cell { display: flex; align-items: center; min-inline-size: 0; }
.workspace-manager__state-chip { white-space: nowrap; max-width: 100%; }
.workspace-manager__state-chip--interactive { cursor: pointer; }
.workspace-manager__state-chip :deep(.v-chip__content) { min-inline-size: 0; }
.workspace-manager__state-label { min-inline-size: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.workspace-manager__state-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto; margin-inline-end: 6px; }
.workspace-manager__state-dot--live { box-shadow: 0 0 0 3px rgba(var(--v-theme-success), .18); }
.workspace-manager__time-relative { font-size: .86rem; font-weight: 500; line-height: 1.3; }
.workspace-manager__time-exact,
.workspace-manager__duration-cell { font-variant-numeric: tabular-nums; }
.workspace-manager__duration-cell { font-size: .86rem; white-space: nowrap; }
.workspace-manager__pool-name { font-size: .86rem; font-weight: 500; line-height: 1.3; }
.workspace-manager__placement-label { line-height: 1.3; }

/* 严格 4 槽位固定网格：主操作(62px) | 诊断(28px) | 删除(28px) | 更多(28px)，跨行完全垂直对齐 */
.workspace-manager__actions-grid {
  display: grid;
  grid-template-columns: 62px 28px 28px 28px;
  align-items: center;
  justify-content: start;
  gap: 4px;
}
.workspace-manager__action-slot {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
}
.workspace-manager__action-slot--primary {
  width: 62px;
  justify-content: flex-start;
}
.workspace-manager__primary-action {
  width: 62px !important;
  min-width: 62px !important;
  height: 26px !important;
  min-height: 26px !important;
  padding-inline: 6px !important;
  border-radius: 6px !important;
  font-size: 12px !important;
  font-weight: 500 !important;
  letter-spacing: 0 !important;
  text-transform: none !important;
}
.workspace-manager__primary-action :deep(.v-btn__prepend) {
  margin-inline-end: 3px !important;
}
.workspace-manager__icon-action {
  width: 28px !important;
  min-width: 28px !important;
  height: 28px !important;
  border-radius: 6px !important;
}
.workspace-manager__mobile-list-title { display: flex; align-items: center; gap: 10px; }

@media (max-width: 600px) {
  .workspace-manager__table-card { border-radius: 12px; }
  .workspace-manager__table :deep(td) { height: 74px; }
}
:deep(.v-card--variant-outlined) { background: rgb(var(--v-theme-surface)); }
</style>
