<script setup lang="ts">
import { computed } from 'vue'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import type { WorkspaceRuntimeFacts } from '../types/workspaceRuntime.ts'


const props = defineProps<{
  workspace: WorkspaceRuntimeFacts
  nowMs: number
}>()

const { t } = useWorkspaceI18n()

const stopped = computed(() => ['stopped', 'dormant', 'expired'].includes(props.workspace.state))
const idleCountdown = computed(() => countdown(props.workspace.idle_deadline, props.nowMs))
const idleTimeoutLabel = computed(() => formatIdleTimeout(props.workspace.idle_timeout_seconds))
const maxRunCountdown = computed(() => countdown(props.workspace.max_run_deadline, props.nowMs))
const storageRecovery = computed(() => props.workspace.storage_recovery_mode === true)
const displayedQuota = computed(() => storageRecovery.value && typeof props.workspace.desired_disk_bytes === 'number' && props.workspace.desired_disk_bytes > 0 ? props.workspace.desired_disk_bytes : props.workspace.disk_quota_bytes)
const storageOverLimit = computed(() => storageRecovery.value || props.workspace.storage_status === 'over_limit')
const bytePercent = computed(() => {
  if (displayedQuota.value <= 0) return 0
  return Math.min(100, Math.round(
    props.workspace.storage_logical_bytes / displayedQuota.value * 100,
  ))
})
const storageColor = computed(() => {
  if (storageOverLimit.value) return 'error'
  if (props.workspace.storage_status === 'warning') return 'warning'
  if (props.workspace.storage_freshness !== 'fresh') return 'default'
  return 'success'
})
const storageLabel = computed(() => {
  const status = storageRecovery.value ? 'over_limit' : props.workspace.storage_status
  const fallback = ({
    unknown: '待采集',
    within_limit: '额度内',
    warning: '接近限额',
    over_limit: '已超限',
  } as Record<string, string>)[status] || '待采集'
  return t(`training_workspace.runtime_status.storage.${status}`, fallback)
})

// 浏览器插件 SFC loader 只转译 <script>，模板表达式按纯 JS 解析，
// 因此模板内不能出现 TS 类型断言；fallback 映射放在 script 内。
const FRESHNESS_FALLBACKS: Record<string, string> = {
  fresh: '采集于',
  stale: '采集过期',
  unknown: '待采集',
}
const storageFreshnessLabel = computed(() =>
  t(
    `training_workspace.runtime_status.storage.freshness.${props.workspace.storage_freshness}`,
    FRESHNESS_FALLBACKS[props.workspace.storage_freshness] || '待采集',
  ),
)

function formatBytes(value: number): string {
  if (!Number.isSafeInteger(value) || value < 0) return t('training_workspace.runtime_status.notAvailable', '—')
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let amount = value
  let unit = 0
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024
    unit += 1
  }
  return `${amount.toFixed(Number.isInteger(amount) ? 0 : 1)} ${units[unit]}`
}

function formatInteger(value: number): string {
  return Number.isSafeInteger(value) && value >= 0
    ? value.toLocaleString()
    : t('training_workspace.runtime_status.notAvailable', '—')
}

function formatMeasuredAt(value: string | null): string {
  if (!value) return t('training_workspace.runtime_status.notCollected', '尚未采集')
  const parsed = Date.parse(value)
  return Number.isFinite(parsed)
    ? new Date(parsed).toLocaleString()
    : t('training_workspace.runtime_status.invalidTime', '时间无效')
}

function countdown(value: string | null, nowMs: number): string | null {
  if (!value) return null
  const deadline = Date.parse(value)
  if (!Number.isFinite(deadline)) return null
  const totalSeconds = Math.max(0, Math.ceil((deadline - nowMs) / 1_000))
  const hours = Math.floor(totalSeconds / 3_600)
  const minutes = Math.floor(totalSeconds % 3_600 / 60)
  const seconds = totalSeconds % 60
  const minuteText = String(minutes).padStart(2, '0')
  const secondText = String(seconds).padStart(2, '0')
  return hours > 0
    ? `${String(hours).padStart(2, '0')}:${minuteText}:${secondText}`
    : `${minuteText}:${secondText}`
}

function formatIdleTimeout(value: number | undefined): string {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 60) return ''
  if (value % 3_600 === 0) return t('training_workspace.runtime_status.duration.hours', '{value} 小时', { value: value / 3_600 })
  if (value % 60 === 0) return t('training_workspace.runtime_status.duration.minutes', '{value} 分钟', { value: value / 60 })
  return t('training_workspace.runtime_status.duration.seconds', '{value} 秒', { value })
}
</script>

<template>
  <div class="workspace-runtime-status mt-3">
    <div class="runtime-status__chips">
      <v-chip v-if="storageRecovery" size="small" color="warning" variant="tonal">{{ t('training_workspace.environment.recoveryMode', '文件恢复模式') }}</v-chip>
      <v-chip v-else-if="!stopped && workspace.dirty_state === 'clean'" size="small" color="success" variant="tonal">
        {{ t('training_workspace.runtime_status.clean', '已保存，Git 工作树干净') }}
      </v-chip>
      <v-chip v-else-if="!stopped && workspace.dirty_state === 'dirty'" size="small" color="warning" variant="tonal">
        {{ t('training_workspace.runtime_status.dirty', '{files} 个未保存文件 · {changes} 项 Git 变更', { files: workspace.unsaved_file_count, changes: workspace.git_change_count }) }}
      </v-chip>
      <v-chip v-else-if="!stopped" size="small" variant="tonal">
        {{ t('training_workspace.runtime_status.editorUnknown', '尚未收到编辑器状态') }}
      </v-chip>
      <v-chip v-if="idleCountdown && !stopped" size="small" color="warning" variant="outlined">
        {{ t('training_workspace.runtime_status.idleStop', '无操作自动停止') }}<span v-if="idleTimeoutLabel">（{{ idleTimeoutLabel }}）</span> {{ idleCountdown }}
      </v-chip>
      <v-chip v-if="maxRunCountdown && !stopped" size="small" color="info" variant="outlined">
        {{ t('training_workspace.runtime_status.maxRun', '最长运行 {value}', { value: maxRunCountdown }) }}
      </v-chip>
      <v-chip size="small" :color="storageColor" variant="tonal">
        {{ t('training_workspace.runtime_status.storage.label', '存储') }} {{ storageLabel }}
      </v-chip>
    </div>

    <v-alert
      v-if="workspace.dirty_state === 'dirty' && !stopped && !storageRecovery"
      type="warning"
      density="compact"
      variant="tonal"
      class="mb-2"
    >
      {{ t('training_workspace.runtime_status.unsavedWarning', '停止前请先保存或提交修改，未落盘内容无法保证恢复。') }}
    </v-alert>

    <div v-if="workspace.runtime_status_at && !stopped && !storageRecovery" class="runtime-status__processes">
      {{ t('training_workspace.runtime_status.processes', '{terminals} 个终端 · {tasks} 个任务', { terminals: workspace.active_terminal_count, tasks: workspace.active_task_count }) }}
      <span v-if="workspace.debug_active"> {{ t('training_workspace.runtime_status.debug', '· 调试会话运行中') }}</span>
    </div>

    <div v-if="displayedQuota > 0" class="runtime-status__storage">
      <div class="runtime-status__storage-heading">
        <span>{{ t('training_workspace.runtime_status.storage.heading', '存储 {used} / {quota}', { used: formatBytes(workspace.storage_logical_bytes), quota: formatBytes(displayedQuota) }) }}</span>
        <span>{{ bytePercent }}%</span>
      </div>
      <v-progress-linear
        :model-value="bytePercent"
        :color="storageColor"
        height="6"
        rounded
      />
      <div class="runtime-status__storage-detail">
        <span v-if="workspace.disk_quota_inodes > 0">{{ t('training_workspace.runtime_status.storage.inodes', 'inode {used} / {quota}', { used: formatInteger(workspace.storage_inodes), quota: formatInteger(workspace.disk_quota_inodes) }) }}</span>
        <span>{{ t('training_workspace.runtime_status.storage.physical', '物理 {value}', { value: formatBytes(workspace.storage_physical_bytes) }) }}</span>
        <span>{{ storageFreshnessLabel }} {{ formatMeasuredAt(workspace.storage_measured_at) }}</span>
      </div>
    </div>

    <v-alert v-if="storageRecovery" type="warning" density="compact" variant="tonal" class="mb-2">
      {{ t('training_workspace.environment.recoveryText', '文件不会自动删除。你可以导出或确认删除指定文件，释放空间后恢复正常编辑。') }}
    </v-alert>
    <v-alert v-else-if="storageOverLimit" type="error" density="compact" variant="tonal" class="mb-2">
      {{ t('training_workspace.runtime_status.overLimit', '当前用量已超出存储上限，新的启动和上传已暂停。命名卷不会即时返回 ENOSPC，请清理文件或联系管理员扩容。') }}
    </v-alert>

    <v-alert
      v-else-if="workspace.storage_freshness !== 'fresh'"
      type="warning"
      density="compact"
      variant="tonal"
      class="mb-2"
    >
      {{ t('training_workspace.runtime_status.stale', '存储用量待更新，下次启动预检时自动刷新。') }}
    </v-alert>

    <v-alert v-if="stopped" type="info" density="compact" variant="tonal" class="runtime-status__recovery">
      <strong>{{ t('training_workspace.runtime_status.recovery_compact_label', '恢复后保留：') }}</strong>
      {{ t('training_workspace.runtime_status.recovery_compact_detail', '文件、Git 与个人配置；终端、调试会话和后台任务不会恢复。') }}
    </v-alert>
  </div>
</template>

<style scoped>
.workspace-runtime-status {
  min-width: 0;
}
.runtime-status__chips { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.runtime-status__processes { color: rgba(var(--v-theme-on-surface), .62); font-size: .78rem; margin: 0 0 12px; }
.runtime-status__storage { margin: 12px 0; }
.runtime-status__storage-heading { color: rgba(var(--v-theme-on-surface), .68); display: flex; font-size: .78rem; justify-content: space-between; margin-bottom: 6px; }
.runtime-status__storage-detail { color: rgba(var(--v-theme-on-surface), .58); display: flex; flex-wrap: wrap; font-size: .73rem; gap: 4px 11px; line-height: 1.45; margin-top: 6px; }
.runtime-status__recovery { margin: 12px 0 0; }
</style>
