import type { Ref } from 'vue'
import type { RuntimeTemplate, SessionRow, Workspace } from '../types/workspaceSession.ts'
import { useWorkspaceI18n } from './useWorkspaceI18n.ts'

export function useWorkspaceSessionPresentation(templates: Ref<RuntimeTemplate[]>, nowMs: Ref<number>) {
  const { t } = useWorkspaceI18n()
  const STANDARD_IDLE_TIMEOUT_SECONDS = 1800
  const STANDARD_MAX_RUNTIME_SECONDS = 43200
  function isStandardPolicy(workspace: Workspace) {
    return workspace.idle_timeout_seconds === STANDARD_IDLE_TIMEOUT_SECONDS
      && workspace.max_runtime_seconds === STANDARD_MAX_RUNTIME_SECONDS
  }
  function policyName(workspace: Workspace) {
    return isStandardPolicy(workspace)
      ? t('training_workspace.manager.policy.standard', '标准策略')
      : t('training_workspace.manager.policy.custom', '自定义策略')
  }
  function templateName(id: string) {
    const template = templates.value.find(item => item.id === id)
    if (!template) return t('training_workspace.manager.legacyTemplate', '历史模板')
    if (/^environment-[0-9a-f-]{8,}$/i.test(template.name)) {
      return `${t('training_workspace.manager.globalEnvironmentTemplate', '全局环境')} v${template.version}`
    }
    return `${template.name} v${template.version}`
  }
  function ownerName(workspace: Workspace) {
    if (workspace.owner_name) return workspace.owner_name
    return t('training_workspace.manager.table.ownerFallback', '未知用户')
  }
  function ownerEmail(workspace: Workspace) {
    return workspace.owner_email || t('training_workspace.manager.table.emailFallback', '—')
  }
  function ownerInitials(name: string) {
    const trimmed = name.trim()
    if (!trimmed) return 'U'
    if (/[\u4e00-\u9fff]/.test(trimmed)) return trimmed.slice(0, 2)
    const parts = trimmed.split(/[\s._-]+/).filter(Boolean)
    if (parts.length >= 2) return (parts[0].charAt(0) + parts[1].charAt(0)).toUpperCase()
    return trimmed.slice(0, 2).toUpperCase()
  }
  function latestActivity(workspace: Workspace): string {
    return workspace.last_activity_at || workspace.updated_at
  }
  function formatTime(value: string | null) {
    if (!value) return t('training_workspace.manager.noValue', '暂无')
    const timestamp = Date.parse(value)
    return Number.isFinite(timestamp)
      ? new Date(timestamp).toLocaleString()
      : t('training_workspace.manager.invalidTime', '时间无效')
  }
  function formatRelativeTime(value: string | null): string {
    if (!value) return t('training_workspace.manager.noActivity', '暂无活动')
    const timestamp = Date.parse(value)
    if (!Number.isFinite(timestamp)) return t('training_workspace.manager.invalidTime', '时间无效')
    const seconds = Math.max(0, Math.floor((nowMs.value - timestamp) / 1_000))
    if (seconds < 60) return t('training_workspace.manager.relative.justNow', '刚刚')
    if (seconds < 3_600) return t('training_workspace.manager.relative.minutes', '{value} 分钟前', { value: Math.floor(seconds / 60) })
    if (seconds < 86_400) return t('training_workspace.manager.relative.hours', '{value} 小时前', { value: Math.floor(seconds / 3_600) })
    return t('training_workspace.manager.relative.days', '{value} 天前', { value: Math.floor(seconds / 86_400) })
  }
  function formatRuntimeDuration(workspace: Workspace): string {
    if (!workspace.last_started_at) return t('training_workspace.manager.noValue', '暂无')
    const start = Date.parse(workspace.last_started_at)
    if (!Number.isFinite(start)) return t('training_workspace.manager.invalidTime', '时间无效')
    const active = ['pending', 'provisioning', 'queued', 'starting', 'running', 'idle', 'stopping'].includes(workspace.state)
    const end = active ? nowMs.value : Date.parse(workspace.stopped_at || workspace.updated_at)
    if (!Number.isFinite(end) || end <= start) return t('training_workspace.manager.duration.minutes', '{value} 分钟', { value: 0 })
    const minutes = Math.floor((end - start) / 60_000)
    if (minutes < 60) return t('training_workspace.manager.duration.minutes', '{value} 分钟', { value: minutes })
    const hours = Math.floor(minutes / 60)
    const rest = minutes % 60
    return rest
      ? t('training_workspace.manager.duration.hoursMinutes', '{hours} 小时 {minutes} 分钟', { hours, minutes: rest })
      : t('training_workspace.manager.duration.hours', '{value} 小时', { value: hours })
  }
  function runtimePoolLabel(workspace: SessionRow): string {
    return workspace.runtime_pool_name || t('training_workspace.manager.unknownPool', '不可用')
  }
  function runtimePlacementLabel(workspace: SessionRow): string {
    if (workspace.runtime_placement_available) return t('training_workspace.manager.node.allocated', '已分配')
    if (workspace.runtime_binding_state && workspace.runtime_binding_state !== 'unbound') {
      return t('training_workspace.manager.node.bindingPending', '绑定中')
    }
    return t('training_workspace.manager.node.unassigned', '尚未分配')
  }
  function formatBytes(value: number) {
    if (!Number.isSafeInteger(value) || value < 0) return '—'
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
    let amount = value
    let unit = 0
    while (amount >= 1024 && unit < units.length - 1) {
      amount /= 1024
      unit += 1
    }
    const digits = Number.isInteger(amount) ? 0 : 1
    return `${amount.toFixed(digits)} ${units[unit]}`
  }
  function formatDuration(value: number) {
    if (!Number.isSafeInteger(value) || value < 0) return '—'
    if (value < 1000) return t('training_workspace.manager.duration.milliseconds', '{value} ms', { value })
    if (value < 60_000) return t('training_workspace.manager.duration.seconds', '{value} s', { value: (value / 1000).toFixed(1) })
    return t('training_workspace.manager.duration.minutes', '{value} min', { value: (value / 60_000).toFixed(1) })
  }
  function stateLabel(state: string) {
    const fallback = ({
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
    } as Record<string, string>)[state]
    return fallback
      ? t(`training_workspace.manager.states.${state}`, fallback)
      : t('training_workspace.manager.states.unknown', '未知状态')
  }
  function stateColor(state: string) {
    if (state === 'running') return 'success'
    if (state === 'idle') return 'warning'
    if (['pending', 'provisioning', 'queued', 'starting', 'stopping', 'deleting'].includes(state)) return 'info'
    if (state === 'failed' || state === 'error' || state === 'expired') return 'error'
    return 'default'
  }
  function stateDotColor(state: string) {
    const color = stateColor(state)
    return color === 'default'
      ? 'rgb(var(--v-theme-on-surface-variant))'
      : `rgb(var(--v-theme-${color}))`
  }
  return { isStandardPolicy, policyName, templateName, ownerName, ownerEmail, ownerInitials, latestActivity, formatTime, formatRelativeTime, formatRuntimeDuration, runtimePoolLabel, runtimePlacementLabel, formatBytes, formatDuration, stateLabel, stateColor, stateDotColor }
}
