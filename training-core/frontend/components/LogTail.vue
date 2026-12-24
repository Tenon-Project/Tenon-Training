<template>
  <section class="training-log-tail" :class="{ 'training-log-tail--compact': compact }" :aria-label="t('training_core.jobDetail.tabs.logs', '日志')">
    <div class="training-log-tail__toolbar">
      <template v-if="compact">
        <v-icon class="me-2 training-log-tail__toolbar-icon" size="18">mdi-console-line</v-icon>
        <span class="training-log-tail__title">{{ t('training_core.log.previewTitle', '日志（最新 {count} 行）', { count: 100 }) }}</span>
      </template>
      <v-spacer />
      <div class="training-log-tail__actions">
        <v-chip v-if="finished" size="small" variant="tonal" color="grey">{{ t('training_core.log.ended', '已结束') }}</v-chip>
        <v-chip v-else-if="streamFailed && !accessError" size="small" variant="tonal" :color="status === 'reconnecting' ? 'warning' : 'error'">
          {{ status === 'reconnecting' ? t('training_core.log.reconnecting') : t('training_core.log.disconnected') }}
        </v-chip>
        <template v-if="compact">
          <v-btn class="training-log-tail__btn" color="default" rounded="lg" size="small" variant="text" prepend-icon="mdi-content-copy" :disabled="visibleLines.length === 0" @click="copyLogs">
            {{ copyState === 'copied' ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制') }}
          </v-btn>
          <v-btn class="training-log-tail__btn" color="default" rounded="lg" size="small" variant="text" prepend-icon="mdi-open-in-new" @click="openFullLogs">
            {{ t('training_core.log.openFull', '打开完整日志') }}
          </v-btn>
        </template>
        <template v-else>
          <v-btn class="training-log-tail__btn" color="default" rounded="lg" size="small" variant="text" prepend-icon="mdi-download" :disabled="exportLines.length === 0" @click="exportLogs">
            {{ t('training_core.log.export', '导出日志') }}
          </v-btn>
          <v-btn
            class="training-log-tail__btn"
            color="default"
            rounded="lg"
            :icon="paused ? 'mdi-play' : 'mdi-pause'"
            size="small"
            variant="text"
            :title="paused ? t('training_core.log.resume', '继续') : t('training_core.log.pause', '暂停')"
            :aria-label="paused ? t('training_core.log.resume') : t('training_core.log.pause')"
            @click="togglePause"
          />
          <v-btn class="training-log-tail__btn" color="error" rounded="lg" icon="mdi-delete-sweep-outline" size="small" variant="text" :disabled="visibleLines.length === 0" :title="t('training_core.log.clear')" :aria-label="t('training_core.log.clear')" @click="clearLogs" />
        </template>
      </div>
    </div>
    <v-progress-linear v-if="loading || status === 'connecting'" height="2" indeterminate color="primary" :aria-label="t('training_core.common.loading')" />
    <v-alert v-if="accessError || historyFailed || streamFailed" type="warning" variant="tonal" density="compact" class="ma-3">
      {{ errorText }}
      <template v-if="!accessError" #append><v-btn color="default" rounded="lg" size="small" variant="text" :loading="retrying" :disabled="retrying" @click="retry">{{ t('training_core.common.actions.retry') }}</v-btn></template>
    </v-alert>
    <v-alert v-if="copyState === 'failed'" type="warning" variant="tonal" density="compact" class="ma-2">{{ t('training_core.log.errors.copyFailed') }}</v-alert>
    <div v-if="hasOlder && !compact && !paused && !scrollable" class="d-flex justify-center">
      <v-btn variant="text" size="small" :loading="olderLoading" :disabled="olderLoading" @click="requestOlder">{{ t('training_core.log.loadOlder', '加载更早日志') }}</v-btn>
    </div>
    <pre v-if="visibleLines.length" ref="logBox" class="training-log-tail__content" :class="{ 'training-log-tail__content--paused': paused }" tabindex="0" @scroll.passive="onLogScroll" @wheel.passive="onLogWheel" @touchstart.passive="onLogTouchStart" @touchmove.passive="onLogTouchMove" @keydown="onLogKeydown"><template v-for="(record, index) in visibleRecords" :key="record.key ?? index"><template v-if="index > 0">{{ '\n' }}</template><span :data-log-line-key="record.key"><template v-if="record.spans"><template v-for="(span, spanIndex) in record.spans" :key="spanIndex"><span v-if="span.style" :style="span.style">{{ span.text }}</span><template v-else>{{ span.text }}</template></template></template><template v-else>{{ record.text }}</template></span></template></pre>
    <div v-if="visibleLines.length === 0 && !accessError && !historyFailed && !streamFailed && (cleared || (!loading && status !== 'connecting')) && (!finished || currentRecords.length === 0)" class="training-log-tail__empty" role="status">
      <v-icon icon="mdi-console-line" size="28" />
      <span>
        {{ cleared ? t('training_core.log.clearedWindow') : finished ? t('training_core.log.emptyFinished') : t('training_core.log.waiting') }}
      </span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ref, computed, watch, toRef, nextTick, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useJobLogs } from '../composables/useJobLogs.ts'
import { type JobLogLine } from '../composables/jobLogBuffer.ts'
import { formatPreparationLog } from '../composables/preparationLogLocale.ts'

const props = withDefaults(defineProps<{ jobId: string; compact?: boolean; finished?: boolean }>(), { compact: false, finished: false })
const { t } = useTrainingI18n()
const route = useRoute(), router = useRouter()
const { records, loading, historyFailed, status, accessError, hasOlder, olderLoading, olderFailed, cleared, retry, clear, loadOlder } = useJobLogs(toRef(props, 'jobId'), toRef(props, 'finished'))
const following = ref(true)
const scrollable = ref(false)
let scrollEpoch = 0
let touchStartY: number | null = null
const paused = ref(false), frozenLines = ref<JobLogLine[]>([])
const copyState = ref<'idle' | 'copied' | 'failed'>('idle')
const logBox = ref<HTMLPreElement | null>(null)
let copyGeneration = 0
let logResizeObserver: ResizeObserver | null = null
const currentRecords = computed(() => accessError.value ? [] : paused.value ? frozenLines.value : records.value)
const visibleRecords = computed<JobLogLine[]>(() => {
  const visible = currentRecords.value.flatMap(record => {
    if (!record.preparation) return [record]
    const text = formatPreparationLog(record.text, t, 'primary')
    return text === null ? [] : [{ ...record, text }]
  })
  return props.compact ? visible.slice(-100) : visible
})
const exportLines = computed(() => currentRecords.value.map(record =>
  record.preparation ? formatPreparationLog(record.text, t) : record.text))
const visibleLines = computed(() => visibleRecords.value.map(record => record.text))
const retrying = computed(() => loading.value || status.value === 'connecting')
const streamFailed = computed(() => status.value === 'failed' || status.value === 'reconnecting')
const errorText = computed(() => accessError.value
  ? t(accessError.value === 'denied' ? 'training_core.jobDetail.accessDenied' : 'training_core.jobDetail.notFound')
  : historyFailed.value ? t('training_core.log.errors.historyFailed') : t('training_core.log.errors.ticketFailed'))
watch(paused, value => { if (value) frozenLines.value = [...records.value] })
watch(() => props.jobId, () => { paused.value = false; following.value = true; frozenLines.value = []; copyState.value = 'idle' }, { flush: 'sync' })
watch(accessError, value => { if (value) { paused.value = false; following.value = true; frozenLines.value = []; copyState.value = 'idle' } }, { flush: 'sync' })
function updateScrollable(): void {
  const box = logBox.value
  scrollable.value = Boolean(box && box.scrollHeight > box.clientHeight + 2)
}
function requestOlder(): void {
  if (props.compact || paused.value || olderLoading.value || !hasOlder.value) return
  following.value = false
  void loadOlder()
}
function onLogScroll(): void {
  const box = logBox.value
  if (!box || paused.value) return
  scrollEpoch++
  updateScrollable()
  following.value = box.scrollHeight - box.scrollTop - box.clientHeight <= 24
  if (scrollable.value && box.scrollTop <= 32 && !following.value && !olderFailed.value) requestOlder()
}
function requestAtTop(): void {
  if (logBox.value && logBox.value.scrollTop <= 32 && !olderFailed.value) requestOlder()
}
function onLogWheel(event: WheelEvent): void { if (event.deltaY < 0) requestAtTop() }
function onLogTouchStart(event: TouchEvent): void { touchStartY = event.touches.length === 1 ? event.touches[0]!.clientY : null }
function onLogTouchMove(event: TouchEvent): void {
  if (touchStartY !== null && event.touches.length === 1 && event.touches[0]!.clientY - touchStartY > 8) {
    touchStartY = event.touches[0]!.clientY
    requestAtTop()
  }
}
function onLogKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowUp' || event.key === 'PageUp' || event.key === 'Home') requestAtTop()
}
function togglePause(): void {
  paused.value = !paused.value
  if (!paused.value) { following.value = true; void nextTick(scrollToLatest) }
}
function scrollToLatest(): void { if (!paused.value && following.value && logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight }
watch(visibleRecords, () => {
  const box = logBox.value
  const epoch = scrollEpoch
  const top = box?.getBoundingClientRect().top ?? 0
  const anchor = box && !following.value && !paused.value
    ? [...box.querySelectorAll<HTMLElement>('[data-log-line-key]')].find(line => line.getBoundingClientRect().bottom > top)
    : undefined
  const key = anchor?.dataset.logLineKey
  const offset = anchor ? anchor.getBoundingClientRect().top - top : 0
  void nextTick(() => {
    updateScrollable()
    if (paused.value) return
    if (following.value) { scrollToLatest(); return }
    if (!box || box !== logBox.value || epoch !== scrollEpoch || !key) return
    const match = [...box.querySelectorAll<HTMLElement>('[data-log-line-key]')].find(line => line.dataset.logLineKey === key)
    if (match) box.scrollTop += match.getBoundingClientRect().top - box.getBoundingClientRect().top - offset
  })
})
watch(logBox, box => {
  logResizeObserver?.disconnect()
  logResizeObserver = null
  updateScrollable()
  if (!box || typeof ResizeObserver === 'undefined') return
  logResizeObserver = new ResizeObserver(() => { if (logBox.value === box) { updateScrollable(); scrollToLatest() } })
  logResizeObserver.observe(box)
}, { flush: 'post' })
onBeforeUnmount(() => { copyGeneration++; logResizeObserver?.disconnect() })
function clearLogs(): void { following.value = true; clear(); frozenLines.value = []; copyState.value = 'idle' }
async function copyLogs(): Promise<void> {
  if (!visibleLines.value.length) return
  const serial = copyGeneration
  try {
    await navigator.clipboard.writeText(visibleLines.value.join('\n'))
    if (serial === copyGeneration) copyState.value = 'copied'
  } catch { if (serial === copyGeneration) copyState.value = 'failed' }
}
watch(visibleLines, () => { copyGeneration++; copyState.value = 'idle' }, { flush: 'sync' })
function openFullLogs(): void { void router.push({ path: route.path, query: { ...route.query, tab: 'logs' }, hash: route.hash }) }
function exportLogs(): void {
  if (!exportLines.value.length) return
  const blob = new Blob([`${exportLines.value.join('\n')}\n`], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob), link = document.createElement('a')
  link.href = url
  link.download = `training-job-${props.jobId.replace(/[^A-Za-z0-9._-]+/g, '-') || 'logs'}.log`
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}
</script>

<style scoped>
.training-log-tail__toolbar {
  display: flex;
  align-items: center;
  min-height: 52px;
  padding: 6px 12px 6px 16px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-log-tail__toolbar-icon {
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.training-log-tail__title {
  font-size: 0.875rem;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.training-log-tail__actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.training-log-tail__btn {
  text-transform: none;
  letter-spacing: 0;
  font-weight: 500;
}

.training-log-tail__btn:not(.text-error) {
  color: rgba(var(--v-theme-on-surface), 0.78) !important;
}

.training-log-tail__btn:not(.text-error):hover:not(:disabled) {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.training-log-tail:not(.training-log-tail--compact) .training-log-tail__toolbar {
  min-height: 40px;
  padding: 4px 12px;
  font-size: 14px;
  line-height: 24px;
}

.training-log-tail {
  display: grid;
  gap: 0;
  min-width: 0;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  --training-log-background: #111b2a;
  --training-log-foreground: #e7edf5;
}

.training-log-tail__content {
  background: var(--training-log-background);
  color: var(--training-log-foreground);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  line-height: 1.55;
  padding: 12px 14px;
  margin: 0;
  max-height: min(55dvh, 26rem);
  overflow: auto;
  overflow-anchor: none;
  scrollbar-width: thin;
  white-space: pre-wrap;
  word-break: break-all;
}

.v-theme--dark .training-log-tail {
  --training-log-background: rgb(var(--v-theme-surface));
  --training-log-foreground: rgb(var(--v-theme-on-surface));
}

.training-log-tail__content--paused {
  color: color-mix(in srgb, var(--training-log-foreground) 60%, transparent);
}

.training-log-tail--compact .training-log-tail__toolbar {
  min-height: 48px;
  padding: 4px 12px 4px 16px;
}

.training-log-tail--compact .training-log-tail__content {
  max-height: min(40dvh, 15rem);
}

.training-log-tail--compact .training-log-tail__empty {
  height: auto;
  min-height: 96px;
  padding: 16px;
}

.training-log-tail--compact .training-log-tail__actions {
  flex-wrap: wrap;
  justify-content: flex-end;
}

.training-log-tail__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: min(30dvh, 12rem);
  padding: 24px;
  background: var(--training-log-background);
  color: var(--training-log-foreground);
  font-size: 13px;
}

.training-log-tail__empty > * {
  opacity: 0.72;
}

@media (max-width: 700px) {
  .training-log-tail__toolbar {
    flex-wrap: wrap;
    gap: 8px;
    padding: 8px 12px;
  }

  .training-log-tail__toolbar :deep(.v-spacer) {
    display: none;
  }

  .training-log-tail__actions {
    width: 100%;
    justify-content: flex-end;
  }
}
</style>
