<template>
  <v-dialog
    :model-value="modelValue"
    max-width="900"
    scrollable
    @update:model-value="onDialogModelUpdate"
  >
    <v-card class="wheelhouse-log-dialog" data-test="wheelhouse-log-dialog">
      <v-card-title class="wheelhouse-log-dialog__header">
        <v-icon class="wheelhouse-log-dialog__header-icon" icon="mdi-console-line" />
        <div class="wheelhouse-log-dialog__title">
          <h3>{{ t('training_core.wheelhouseLog.title', '构建日志') }}</h3>
          <p>{{ versionLabel }}</p>
        </div>
        <v-chip
          size="small"
          variant="tonal"
          :color="statusColor"
          class="wheelhouse-log-dialog__status"
          data-test="wheelhouse-log-status"
        >
          <v-icon start size="x-small">{{ statusIcon }}</v-icon>
          {{ statusText }}
        </v-chip>
        <v-btn
          icon="mdi-close"
          variant="text"
          density="comfortable"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="wheelhouse-log-close"
          @click="close"
        />
      </v-card-title>

      <v-divider />

      <v-card-text class="wheelhouse-log-dialog__body">
        <v-alert
          v-if="accessError"
          type="warning"
          variant="tonal"
          density="compact"
          class="mb-3"
          data-test="wheelhouse-log-access-error"
        >
          {{ accessErrorText }}
        </v-alert>
        <v-alert
          v-else-if="historyFailed && !lines"
          type="error"
          variant="tonal"
          density="compact"
          class="mb-3"
          data-test="wheelhouse-log-history-error"
        >
          {{ t('training_core.wheelhouseLog.errors.historyFailed', '读取构建日志失败，请重试。') }}
          <template #append>
            <v-btn variant="text" :loading="loading" :disabled="loading" @click="retry">
              {{ t('training_core.common.actions.retry', '重试') }}
            </v-btn>
          </template>
        </v-alert>
        <v-alert
          v-else-if="terminal?.status === 'failed'"
          type="error"
          variant="tonal"
          density="compact"
          class="mb-3"
          data-test="wheelhouse-log-failed"
        >
          {{ terminal.errorMessage || t('training_core.wheelhouseLog.errors.buildFailed', '构建失败，请检查下方日志。') }}
        </v-alert>

        <v-progress-linear
          v-if="loading || status === 'connecting'"
          indeterminate
          color="primary"
          class="mb-2"
          :aria-label="t('training_core.common.loading', '加载中')"
        />

        <pre
          v-if="lines"
          ref="logBox"
          class="wheelhouse-log-dialog__content"
          data-test="wheelhouse-log-content"
        >{{ lines }}</pre>
        <div
          v-else-if="!loading && !accessError && !historyFailed"
          class="wheelhouse-log-dialog__empty"
          role="status"
          data-test="wheelhouse-log-empty"
        >
          <v-icon icon="mdi-console-line" size="28" />
          <span>{{ emptyText }}</span>
        </div>

        <p v-if="truncated" class="text-caption text-medium-emphasis mt-2 mb-0">
          {{ t('training_core.wheelhouseLog.truncated', '日志超出上限，仅显示最新部分。') }}
        </p>
      </v-card-text>

      <v-divider />

      <v-card-actions class="wheelhouse-log-dialog__actions">
        <v-btn
          variant="text"
          prepend-icon="mdi-download"
          :disabled="!lines"
          data-test="wheelhouse-log-export"
          @click="exportLogs"
        >
          {{ t('training_core.wheelhouseLog.actions.export', '导出日志') }}
        </v-btn>
        <v-btn
          variant="text"
          prepend-icon="mdi-content-copy"
          :disabled="!lines"
          data-test="wheelhouse-log-copy"
          @click="copyLogs"
        >
          {{ copyState === 'copied'
            ? t('training_core.wheelhouseLog.actions.copied', '已复制')
            : t('training_core.wheelhouseLog.actions.copy', '复制') }}
        </v-btn>
        <v-spacer />
        <v-btn variant="text" data-test="wheelhouse-log-dismiss" @click="close">
          {{ t('training_core.common.actions.close', '关闭') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, toRef, watch } from 'vue'
import { useWheelhouseBuildLog, type WheelhouseTerminalState } from '../composables/useWheelhouseBuildLog.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = withDefaults(defineProps<{
  modelValue: boolean
  presetId: string
  versionId: string
  buildId: string
  versionNumber: number
}>(), { versionNumber: 0 })

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'finished', status: string): void
}>()

const { t } = useTrainingI18n()
const logBox = ref<HTMLPreElement | null>(null)
const copyState = ref<'idle' | 'copied' | 'failed'>('idle')
const visible = computed(() => props.modelValue)

const { text, truncated, loading, historyFailed, accessError, status, terminal, retry } = useWheelhouseBuildLog({
  buildId: toRef(props, 'buildId'),
  enabled: visible,
  ticketPath: () => ({ presetId: props.presetId, versionId: props.versionId }),
  onFinished: (next: string) => emit('finished', next),
})

const lines = computed(() => text.value)

const versionLabel = computed(() => props.versionNumber > 0
  ? t('training_core.envPresetVersions.versionLabel', 'v{version}', { version: props.versionNumber })
  : '')

const effectiveTerminal = computed<WheelhouseTerminalState | null>(() => terminal.value)

const statusText = computed(() => {
  if (effectiveTerminal.value) {
    return effectiveTerminal.value.status === 'ready'
      ? t('training_core.wheelhouseLog.status.succeeded', '构建完成')
      : t('training_core.wheelhouseLog.status.failed', '构建失败')
  }
  if (accessError.value) return t('training_core.wheelhouseLog.status.unavailable', '不可用')
  if (status.value === 'open') return t('training_core.wheelhouseLog.status.streaming', '实时接收中')
  if (status.value === 'reconnecting') return t('training_core.wheelhouseLog.status.reconnecting', '连接中断，正在重连')
  if (status.value === 'closed') return t('training_core.wheelhouseLog.status.closed', '已结束')
  if (status.value === 'failed') return t('training_core.wheelhouseLog.status.disconnected', '实时连接已断开')
  if (loading.value || status.value === 'connecting') return t('training_core.wheelhouseLog.status.connecting', '连接中')
  return t('training_core.wheelhouseLog.status.idle', '等待日志')
})

const statusColor = computed(() => {
  if (effectiveTerminal.value) return effectiveTerminal.value.status === 'ready' ? 'success' : 'error'
  if (accessError.value) return 'warning'
  if (status.value === 'open') return 'success'
  if (status.value === 'reconnecting') return 'warning'
  if (status.value === 'failed') return 'error'
  return 'info'
})

const statusIcon = computed(() => {
  if (effectiveTerminal.value) return effectiveTerminal.value.status === 'ready' ? 'mdi-check-circle' : 'mdi-alert-circle'
  if (accessError.value) return 'mdi-shield-alert-outline'
  if (status.value === 'open') return 'mdi-circle'
  if (status.value === 'reconnecting' || status.value === 'failed') return 'mdi-alert-circle-outline'
  return 'mdi-progress-clock'
})

const accessErrorText = computed(() => accessError.value === 'denied'
  ? t('training_core.wheelhouseLog.errors.denied', '你没有查看该构建日志的权限。')
  : t('training_core.wheelhouseLog.errors.missing', '该版本还没有 wheel 缓存构建记录。'))

const emptyText = computed(() => {
  if (status.value === 'closed' || effectiveTerminal.value) {
    return t('training_core.wheelhouseLog.empty.finished', '构建已结束，没有产生日志输出。')
  }
  return t('training_core.wheelhouseLog.empty.waiting', '等待构建输出...')
})

function scrollToLatest(): void {
  const box = logBox.value
  if (box) box.scrollTop = box.scrollHeight
}

watch(lines, () => { void nextTick(scrollToLatest) })
watch(logBox, box => {
  if (box) void nextTick(scrollToLatest)
}, { flush: 'post' })
watch(() => props.versionId, () => { copyState.value = 'idle' }, { flush: 'sync' })

function close(): void {
  emit('update:modelValue', false)
}

function onDialogModelUpdate(value: boolean): void {
  if (!value) close()
}

async function copyLogs(): Promise<void> {
  if (!lines.value) return
  try {
    await navigator.clipboard.writeText(lines.value)
    copyState.value = 'copied'
  } catch {
    copyState.value = 'failed'
  }
}

function exportLogs(): void {
  if (!lines.value) return
  const blob = new Blob([`${lines.value}\n`], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `wheelhouse-build-${props.versionId.replace(/[^A-Za-z0-9._-]+/g, '-') || 'log'}.log`
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}

onBeforeUnmount(() => { copyState.value = 'idle' })
</script>

<style scoped>
.wheelhouse-log-dialog__header {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.wheelhouse-log-dialog__header-icon {
  flex: 0 0 auto;
}

.wheelhouse-log-dialog__title {
  min-width: 0;
  flex: 1;
}

.wheelhouse-log-dialog__title h3 {
  margin: 0;
  font-size: 1.05rem;
  font-weight: 700;
  overflow-wrap: anywhere;
}

.wheelhouse-log-dialog__title p {
  margin: 2px 0 0;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 0.8rem;
}

.wheelhouse-log-dialog__status {
  flex: 0 0 auto;
}

.wheelhouse-log-dialog__body {
  display: flex;
  min-width: 0;
  flex-direction: column;
}

.wheelhouse-log-dialog__content {
  min-height: 240px;
  max-height: min(60dvh, 32rem);
  margin: 0;
  padding: 12px;
  overflow: auto;
  border-radius: 8px;
  background: #111b2a;
  color: #e7edf5;
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
}

.v-theme--dark .wheelhouse-log-dialog__content {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.wheelhouse-log-dialog__empty {
  display: flex;
  min-height: 200px;
  align-items: center;
  justify-content: center;
  flex-direction: column;
  gap: 8px;
  border-radius: 8px;
  background: #111b2a;
  color: #e7edf5;
  font-size: 14px;
}

.v-theme--dark .wheelhouse-log-dialog__empty {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.wheelhouse-log-dialog__empty > * {
  opacity: 0.72;
}

.wheelhouse-log-dialog__actions {
  flex-wrap: wrap;
  gap: 4px;
}

@media (max-width: 700px) {
  .wheelhouse-log-dialog__header {
    flex-wrap: wrap;
  }

  .wheelhouse-log-dialog__title {
    flex: 1 1 100%;
    order: 2;
  }

  .wheelhouse-log-dialog__status {
    order: 3;
  }

  .wheelhouse-log-dialog__content {
    max-height: min(50dvh, 22rem);
  }
}
</style>
