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
  <v-dialog
    :model-value="modelValue"
    max-width="560"
    scrollable
    :aria-label="t('training_workspace.stop_dialog.title', { name: workspace?.name || '' })"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="workspace-stop">
      <v-card-title class="workspace-stop__header">
        <span class="workspace-stop__header-icon" aria-hidden="true">
          <v-icon icon="mdi-stop-circle-outline" size="26" />
        </span>
        <h2 class="workspace-stop__title">{{ t('training_workspace.stop_dialog.title', { name: workspace?.name || '' }) }}</h2>
      </v-card-title>

      <v-card-text class="workspace-stop__body">
        <v-alert
          v-if="hasActiveTasks"
          type="warning"
          variant="tonal"
          density="comfortable"
          class="workspace-stop__alert"
        >
          <div class="workspace-stop__alert-heading">{{ t('training_workspace.stop_dialog.active_tasks_warning', { count: workspace?.active_task_count || 0 }) }}<span v-if="workspace?.debug_active">{{ t('training_workspace.stop_dialog.and_debug_session') }}</span>。</div>
          <p>{{ t('training_workspace.stop_dialog.active_tasks_advice') }}</p>
        </v-alert>

        <v-alert
          v-if="forced && hasUnsaved"
          type="error"
          variant="tonal"
          density="comfortable"
          class="workspace-stop__alert"
        >
          <div class="workspace-stop__alert-heading">{{ t('training_workspace.stop_dialog.forced_with_unsaved_title') }}</div>
          <p>{{ t('training_workspace.stop_dialog.forced_with_unsaved_advice') }}</p>
        </v-alert>

        <section class="workspace-stop__group workspace-stop__group--kept" data-testid="stop-recoverable">
          <h3 class="workspace-stop__group-title">
            <v-icon icon="mdi-check-circle-outline" size="20" aria-hidden="true" />
            {{ t('training_workspace.stop_dialog.recoverable_label') }}
          </h3>
          <ul class="workspace-stop__list">
            <li>{{ t('training_workspace.stop_dialog.recoverable_files') }}</li>
            <li>{{ t('training_workspace.stop_dialog.recoverable_git_home') }}</li>
          </ul>
        </section>

        <section class="workspace-stop__group workspace-stop__group--lost" data-testid="stop-non-recoverable">
          <h3 class="workspace-stop__group-title">
            <v-icon icon="mdi-alert-circle-outline" size="20" aria-hidden="true" />
            {{ t('training_workspace.stop_dialog.non_recoverable_label') }}
          </h3>
          <ul class="workspace-stop__list">
            <li>{{ t('training_workspace.stop_dialog.non_recoverable_terminal') }}</li>
            <li>{{ t('training_workspace.stop_dialog.non_recoverable_debug') }}</li>
            <li>{{ t('training_workspace.stop_dialog.non_recoverable_background') }}</li>
          </ul>
        </section>

        <v-alert type="warning" variant="tonal" density="comfortable" class="workspace-stop__alert">
          {{ t('training_workspace.stop_dialog.unsaved_may_be_lost') }}
        </v-alert>
        <v-checkbox
          v-if="hasUnsaved"
          v-model="acknowledged"
          density="comfortable"
          hide-details="auto"
          class="workspace-stop__acknowledge"
          :label="t('training_workspace.stop_dialog.acknowledge_label')"
        />
      </v-card-text>

      <v-card-actions class="workspace-stop__actions">
        <v-btn
          variant="text"
          :disabled="loading"
          @click="emit('update:modelValue', false)"
        >{{ t('training_workspace.stop_dialog.cancel') }}</v-btn>
        <v-btn
          color="error"
          variant="flat"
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

<style scoped>
.workspace-stop {
  border-radius: 14px;
}
.workspace-stop__header {
  display: flex;
  align-items: flex-start;
  gap: 14px;
  padding: 22px 24px 18px;
  white-space: normal;
}
.workspace-stop__header-icon {
  display: grid;
  place-items: center;
  flex: 0 0 44px;
  width: 44px;
  height: 44px;
  border-radius: 12px;
  color: rgb(var(--v-theme-error));
  background: rgba(var(--v-theme-error), .1);
}
.workspace-stop__title {
  margin: 7px 0 0;
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 20px;
  line-height: 1.45;
  font-weight: 650;
  overflow-wrap: anywhere;
  white-space: normal;
}
.workspace-stop__body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
  padding: 0 24px 20px !important;
}
.workspace-stop__alert {
  font-size: 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.workspace-stop__alert-heading {
  font-weight: 650;
}
.workspace-stop__alert p {
  margin: 5px 0 0;
}
.workspace-stop__group {
  --stop-group-color: var(--v-theme-success);
  border: 1px solid rgba(var(--stop-group-color), .32);
  border-radius: 10px;
  padding: 13px 16px;
  min-width: 0;
  background: rgba(var(--stop-group-color), .055);
}
.workspace-stop__group--lost {
  --stop-group-color: var(--v-theme-warning);
}
.workspace-stop__group-title {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 8px;
  font-size: 15px;
  line-height: 1.5;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}
.workspace-stop__group-title .v-icon {
  flex: 0 0 20px;
  color: rgb(var(--stop-group-color));
}
.workspace-stop__list {
  margin: 0;
  padding-inline-start: 1.4rem;
  list-style: disc outside;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.workspace-stop__list li + li {
  margin-block-start: 4px;
}
.workspace-stop__list li::marker {
  color: rgb(var(--stop-group-color));
}
.workspace-stop__acknowledge {
  margin-top: 2px;
}
.workspace-stop__acknowledge :deep(.v-label) {
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.workspace-stop__actions {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  border-top: 1px solid rgba(var(--v-border-color), .14);
  padding: 14px 24px;
}
.workspace-stop__actions :deep(.v-btn) {
  min-height: 44px;
  max-width: 100%;
  height: auto;
  margin: 0 !important;
  text-transform: none;
}
.workspace-stop__actions :deep(.v-btn__content) {
  white-space: normal;
}
@media (max-width: 480px) {
  .workspace-stop__header {
    gap: 12px;
    padding: 16px 16px 14px;
  }
  .workspace-stop__header-icon {
    flex-basis: 40px;
    width: 40px;
    height: 40px;
  }
  .workspace-stop__title {
    font-size: 18px;
    margin-top: 6px;
  }
  .workspace-stop__body {
    padding: 0 16px 16px !important;
  }
  .workspace-stop__group {
    padding: 12px;
  }
  .workspace-stop__actions {
    padding: 12px 16px;
  }
}
</style>
