<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

/**
 * 停止确认对话框（R32 / 设计 4.3）。
 *
 * 停止 Workspace 前向用户明确区分：
 * - 可恢复的落盘数据：已保存文件、Git working tree、.git、HOME 和
 *   code-server 持久配置；
 * - 不可恢复的运行态：终端进程、监听端口、内存变量、调试器和未成功写盘
 *   的 buffer。
 *
 * 当 Runtime 仍有活动任务或调试会话时，提示用户先通过 code-server 扩展
 * 提交为训练任务或受控后台任务，避免直接 stop 丢失长时运行命令。
 */

export interface WorkspaceStopFacts {
  id: string
  name: string
  state: string
  dirty_state: 'unknown' | 'clean' | 'dirty'
  unsaved_file_count: number
  git_change_count: number
  active_terminal_count: number
  active_task_count: number
  debug_active: boolean
  idle_deadline: string | null
  max_run_deadline: string | null
}

const props = defineProps<{
  modelValue: boolean
  workspace: WorkspaceStopFacts | null
  loading: boolean
  forced?: boolean
}>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  confirm: []
}>()

const { t } = useI18n()

const acknowledged = ref(false)

const dirty = computed(() => props.workspace?.dirty_state === 'dirty')
const hasActiveTasks = computed(() => (props.workspace?.active_task_count || 0) > 0 || !!props.workspace?.debug_active)
const hasUnsaved = computed(() => dirty.value || (props.workspace?.unsaved_file_count || 0) > 0)
const forced = computed(() => props.forced === true || isMaxRunDeadlineReached.value)

const isMaxRunDeadlineReached = computed(() => {
  const deadline = props.workspace?.max_run_deadline
  if (!deadline) return false
  const parsed = Date.parse(deadline)
  return Number.isFinite(parsed) && parsed <= Date.now()
})

const canConfirm = computed(() => acknowledged.value || !hasUnsaved.value)

watch(() => props.modelValue, open => {
  if (open) {
    acknowledged.value = false
  }
})

function submit() {
  if (!canConfirm.value) return
  emit('confirm')
}
</script>

<template>
  <v-dialog :model-value="modelValue" max-width="560" @update:model-value="emit('update:modelValue', $event)">
    <v-card>
      <v-card-title>{{ t('training_workspace.stop_dialog.title', { name: workspace?.name || '' }) }}</v-card-title>
      <v-card-text>
        <v-alert
          v-if="hasActiveTasks"
          type="warning"
          variant="tonal"
          density="compact"
          class="mb-3"
        >
          {{ t('training_workspace.stop_dialog.active_tasks_warning', { count: workspace?.active_task_count || 0 }) }}<span v-if="workspace?.debug_active">{{ t('training_workspace.stop_dialog.and_debug_session') }}</span>。
          {{ t('training_workspace.stop_dialog.active_tasks_advice') }}
        </v-alert>

        <v-alert
          v-if="forced && hasUnsaved"
          type="error"
          variant="tonal"
          density="compact"
          class="mb-3"
        >
          {{ t('training_workspace.stop_dialog.forced_with_unsaved_title') }}
          {{ t('training_workspace.stop_dialog.forced_with_unsaved_advice') }}
        </v-alert>

        <div class="text-body-2 mb-2">{{ t('training_workspace.stop_dialog.recoverable_label') }}</div>
        <ul class="text-body-2 text-medium-emphasis mb-3">
          <li>{{ t('training_workspace.stop_dialog.recoverable_files') }}</li>
          <li>{{ t('training_workspace.stop_dialog.recoverable_git_home') }}</li>
        </ul>

        <div class="text-body-2 mb-2">{{ t('training_workspace.stop_dialog.non_recoverable_label') }}</div>
        <ul class="text-body-2 text-medium-emphasis mb-3">
          <li>{{ t('training_workspace.stop_dialog.non_recoverable_terminal') }}</li>
          <li>{{ t('training_workspace.stop_dialog.non_recoverable_debug') }}</li>
          <li>{{ t('training_workspace.stop_dialog.non_recoverable_background') }}</li>
        </ul>

        <v-checkbox
          v-if="hasUnsaved"
          v-model="acknowledged"
          density="compact"
          hide-details="auto"
          :label="t('training_workspace.stop_dialog.acknowledge_label')"
        />
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn :disabled="loading" @click="emit('update:modelValue', false)">{{ t('training_workspace.stop_dialog.cancel') }}</v-btn>
        <v-btn
          color="warning"
          :disabled="!canConfirm || loading"
          :loading="loading"
          @click="submit"
        >
          {{ t('training_workspace.stop_dialog.confirm') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>
