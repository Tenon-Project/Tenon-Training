<template>
  <section v-if="viewerContract" class="training-business-log" :class="{ 'training-business-log--compact': compact }" :aria-label="t('training_core.jobDetail.tabs.logs', '日志')">
    <v-alert v-if="accessError || historyFailed || streamFailed" type="warning" variant="tonal" density="compact" class="ma-2">
      {{ errorText }}
      <template v-if="!accessError" #append><v-btn size="small" variant="text" :disabled="retrying" @click="retry">{{ t('training_core.common.actions.retry') }}</v-btn></template>
    </v-alert>
    <v-alert v-if="viewerGap && !accessError" type="warning" variant="tonal" density="compact" class="ma-2" role="status">{{ t('training_core.log.captureGap', '部分训练日志未能采集') }}</v-alert>
    <v-alert v-if="exportWarning" type="warning" variant="tonal" density="compact" class="ma-2">{{ exportWarning }}</v-alert>
    <v-progress-linear v-if="loading || status === 'connecting'" height="2" indeterminate color="primary" />
    <LogViewer
      v-if="!accessError"
      :key="`${jobId}:${selectedExecution}`"
      :resource-key="`${jobId}:${selectedExecution}`"
      :source="businessLogSource"
      :streams="[{ value: 'stdout', label: 'stdout' }, { value: 'stderr', label: 'stderr' }]"
      :finished="finished"
      :compact="compact"
      :allow-export="!compact && !selectedExecution"
      :wrap="true"
      @error="onBusinessViewerError"
    >
      <template #toolbar-start>
        <span v-if="compact">{{ t('training_core.log.previewTitle', '日志（最新 {count} 行）', { count: 100 }) }}</span>
        <span v-else-if="finished">{{ t('training_core.log.ended', '已结束') }}</span>
        <span v-else-if="status === 'open'">{{ t('training_core.jobDetail.resourceCharts.live', '实时') }}</span>
        <select v-if="!compact && executionOptions.length" v-model="selectedExecution" class="training-business-log__executions" :aria-label="t('training_core.log.executionScope', '运行记录')">
          <option value="">{{ t('training_core.log.allExecutions', '全部运行记录') }}</option>
          <option v-for="item in executionOptions" :key="item.id" :value="item.id">{{ item.label || item.id.slice(0,8) }}</option>
        </select>
      </template>
      <template #toolbar-end>
        <v-btn v-if="compact" size="small" variant="text" @click="openFullLogs">{{ t('training_core.log.openFull', '打开完整日志') }}</v-btn>
        <v-btn v-else color="error" size="small" variant="text" icon="mdi-delete-sweep-outline" :aria-label="t('training_core.log.clear')" :disabled="!visibleRecords.length" @click="clearLogs" />
      </template>
      <template #empty>{{ cleared ? t('training_core.log.clearedWindow') : finished ? t('training_core.log.emptyFinished') : t('training_core.log.waiting') }}</template>
    </LogViewer>
  </section>
  <section class="training-log-tail" v-else :class="{ 'training-log-tail--compact': compact }" :aria-label="t('training_core.jobDetail.tabs.logs', '日志')">
    <div class="training-log-tail__toolbar">
      <template v-if="compact">
        <v-icon class="me-2 training-log-tail__toolbar-icon" size="18">mdi-console-line</v-icon>
        <span class="training-log-tail__title">{{ t('training_core.log.previewTitle', '日志（最新 {count} 行）', { count: 100 }) }}</span>
      </template>
      <div v-else class="training-log-tail__filters">
        <v-text-field
          v-model="searchQuery"
          class="training-log-tail__search"
          data-test="log-search"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.log.searchPlaceholder', '筛选日志...')"
          :aria-label="t('training_core.log.searchPlaceholder', '筛选日志...')"
        />
        <div
          v-if="visibleRecords.length > 0"
          class="training-log-tail__stream-pills"
          role="group"
          :aria-label="t('training_core.log.streamFilter', '日志流筛选')"
        >
          <button
            type="button"
            class="training-log-tail__pill"
            :class="{ 'training-log-tail__pill--active': streamFilter === 'all' }"
            :aria-pressed="streamFilter === 'all'"
            data-test="log-filter-all"
            @click="streamFilter = 'all'"
          >
            {{ t('training_core.log.filterAll', '全部') }}
            <span class="training-log-tail__pill-count">{{ visibleRecords.length }}</span>
          </button>
          <button
            v-if="stderrCount > 0 || streamFilter === 'stderr'"
            type="button"
            class="training-log-tail__pill training-log-tail__pill--error"
            :class="{ 'training-log-tail__pill--active': streamFilter === 'stderr' }"
            :aria-pressed="streamFilter === 'stderr'"
            data-test="log-filter-stderr"
            @click="streamFilter = 'stderr'"
          >
            stderr
            <span class="training-log-tail__pill-count">{{ stderrCount }}</span>
          </button>
          <button
            v-if="prepCount > 0 || streamFilter === 'prep'"
            type="button"
            class="training-log-tail__pill"
            :class="{ 'training-log-tail__pill--active': streamFilter === 'prep' }"
            :aria-pressed="streamFilter === 'prep'"
            data-test="log-filter-prep"
            @click="streamFilter = 'prep'"
          >
            {{ t('training_core.log.filterPrep', '准备阶段') }}
            <span class="training-log-tail__pill-count">{{ prepCount }}</span>
          </button>
        </div>
        <span
          v-if="hasActiveFilter && visibleRecords.length > 0"
          class="training-log-tail__match-count"
          role="status"
          aria-live="polite"
          data-test="log-match-count"
        >
          {{ t('training_core.log.matchedCount', '{shown} / {total} 行', { shown: displayedRecords.length, total: visibleRecords.length }) }}
        </span>
      </div>
      <v-spacer />
      <div class="training-log-tail__actions">
        <v-chip v-if="finished" size="small" variant="tonal" color="grey">{{ t('training_core.log.ended', '已结束') }}</v-chip>
        <span
          v-else-if="status === 'open' && !accessError"
          class="training-log-tail__live-badge"
          data-test="log-sse-live"
        >
          <span class="training-log-tail__live-dot" aria-hidden="true" />
          {{ t('training_core.jobDetail.resourceCharts.live', '实时') }}
        </span>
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
          <v-btn
            class="training-log-tail__btn"
            :color="wrapLines ? 'primary' : 'default'"
            rounded="lg"
            :icon="wrapLines ? 'mdi-wrap' : 'mdi-wrap-disabled'"
            size="small"
            variant="text"
            :title="wrapLines ? t('training_core.log.disableWrap', '关闭自动换行') : t('training_core.log.enableWrap', '开启自动换行')"
            :aria-label="wrapLines ? t('training_core.log.disableWrap', '关闭自动换行') : t('training_core.log.enableWrap', '开启自动换行')"
            data-test="log-wrap-toggle"
            @click="wrapLines = !wrapLines"
          />
          <v-btn
            class="training-log-tail__btn"
            color="default"
            rounded="lg"
            :icon="copyState === 'copied' ? 'mdi-check' : 'mdi-content-copy'"
            size="small"
            variant="text"
            :disabled="displayedLines.length === 0"
            :title="copyState === 'copied' ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制')"
            :aria-label="copyState === 'copied' ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制')"
            data-test="log-copy-btn"
            @click="copyLogs"
          />
          <v-btn class="training-log-tail__btn" color="default" rounded="lg" size="small" variant="text" prepend-icon="mdi-download" :loading="exporting" :disabled="exporting || Boolean(accessError) || (exportLines.length === 0 && !hasOlder)" @click="exportLogs()">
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
            :aria-label="paused ? t('training_core.log.resume', '继续') : t('training_core.log.pause', '暂停')"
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
    <v-alert v-if="exportWarning" type="warning" variant="tonal" density="compact" class="ma-2">{{ exportWarning }}</v-alert>
    <div v-if="!compact || visibleLines.length || showEmpty" class="training-log-tail__viewport">
      <template v-if="visibleLines.length">
        <div v-if="hasOlder && !compact" class="training-log-tail__older-bar">
          <v-btn
            variant="text"
            size="x-small"
            prepend-icon="mdi-chevron-up"
            class="training-log-tail__older-btn"
            :loading="olderLoading"
            :disabled="olderLoading || paused"
            @click="requestOlder"
          >
            {{ t('training_core.log.loadOlder', '加载更早日志') }}
          </v-btn>
        </div>
        <div v-if="displayedRecords.length === 0" class="training-log-tail__filter-empty" data-test="log-filter-empty">
          <StateIllustration v-if="!compact" name="no-search-results" :width="116" />
          <span>{{ t('training_core.log.noMatch', '没有匹配当前筛选条件的日志') }}</span>
          <v-btn variant="text" size="small" color="primary" @click="resetFilters">
            {{ t('training_core.log.resetFilter', '重置筛选') }}
          </v-btn>
        </div>
        <pre
          v-else
          ref="logBox"
          class="training-log-tail__content"
          :class="{
            'training-log-tail__content--paused': paused,
            'training-log-tail__content--nowrap': !wrapLines && !compact,
          }"
          tabindex="0"
          @scroll.passive="onLogScroll"
          @wheel.passive="onLogWheel"
          @touchstart.passive="onLogTouchStart"
          @touchmove.passive="onLogTouchMove"
          @keydown="onLogKeydown"
        ><template v-for="(record, index) in displayedRecords" :key="record.key ?? index"><template v-if="index > 0">{{ '\n' }}</template><span class="training-log-tail__line" :class="{ 'training-log-tail__line--stderr': record.stream === 'stderr', 'training-log-tail__line--prep': record.preparation }" :data-log-line-key="record.key"><template v-if="record.spans"><template v-for="(span, spanIndex) in record.spans" :key="spanIndex"><span v-if="span.style" :style="span.style">{{ span.text }}</span><template v-else>{{ span.text }}</template></template></template><template v-else>{{ record.text }}</template></span></template></pre>
        <v-btn
          v-if="!compact && !following && !paused && scrollable && displayedRecords.length > 0"
          class="training-log-tail__jump-bottom"
          size="small"
          variant="elevated"
          color="primary"
          rounded="pill"
          prepend-icon="mdi-arrow-down"
          data-test="log-jump-bottom"
          @click="jumpToLatest"
        >
          {{ t('training_core.log.jumpBottom', '回到底部') }}
        </v-btn>
      </template>
      <div v-else-if="showEmpty" class="training-log-tail__empty" role="status">
        <StateIllustration v-if="!compact" name="no-logs" :width="116" />
        <v-icon v-else icon="mdi-console-line" size="28" />
        <span>
          {{ cleared ? t('training_core.log.clearedWindow') : finished ? t('training_core.log.emptyFinished') : t('training_core.log.waiting') }}
        </span>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { StateIllustration, LogViewer, type LogSource, type LogPage } from '@tenon/plugin-ui'
import { ref, computed, watch, toRef, nextTick, onBeforeUnmount, inject } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useJobLogs } from '../composables/useJobLogs.ts'
import { type JobLogLine } from '../composables/jobLogBuffer.ts'
import { formatPreparationLog } from '../composables/preparationLogLocale.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { unwrapTrainingApiPayload, type TrainingHttpClient } from '../composables/useTrainingApi.ts'
import { currentLogLines, logCoverage, logHistory, parseBusinessLogPage } from '../composables/trainingLogViewerSource.ts'
import { searchTrainingLogs } from '../composables/trainingLogSearchStream.ts'

const props = withDefaults(defineProps<{ jobId: string; compact?: boolean; finished?: boolean }>(), { compact: false, finished: false })
const { t } = useTrainingI18n()
const httpClient = inject<TrainingHttpClient | null>('httpClient', null)
const route = useRoute(), router = useRouter()
const selectedExecution = ref('')
const { records, loading, historyFailed, status, accessError, hasOlder, olderLoading, olderFailed, cleared, retry, clear, loadOlder, rejectAccess, viewerContract, viewerHistory, viewerCoverage, viewerExecutions, viewerGap } = useJobLogs(toRef(props, 'jobId'), toRef(props, 'finished'), selectedExecution)
const following = ref(true)
const scrollable = ref(false)
let scrollEpoch = 0
let lastScrollTop = 0
let touchStartY: number | null = null
const paused = ref(false), frozenLines = ref<JobLogLine[]>([])
const copyState = ref<'idle' | 'copied' | 'failed'>('idle')
const exporting = ref(false)
const exportWarning = ref('')
const searchQuery = ref('')
const streamFilter = ref<'all' | 'stderr' | 'prep'>('all')
const wrapLines = ref(true)
const logBox = ref<HTMLPreElement | null>(null)
let copyGeneration = 0
let exportGeneration = 0
let exportController: AbortController | null = null
let logResizeObserver: ResizeObserver | null = null
function cancelActiveExport(): void {
  exportGeneration++
  exportController?.abort()
  exportController = null
  exporting.value = false
}
const currentRecords = computed(() => accessError.value ? [] : paused.value ? frozenLines.value : records.value)
const visibleRecords = computed<JobLogLine[]>(() => {
  const visible = currentRecords.value.flatMap(record => {
    if (!record.preparation) return [record]
    const text = formatPreparationLog(record.text, t, 'primary')
    return text === null ? [] : [{ ...record, text }]
  })
  return props.compact ? visible.slice(-100) : visible
})
const executionOptions = computed(() => {
  const source = Array.isArray(viewerExecutions.value) ? viewerExecutions.value : []
  const options = source.flatMap(row => {
    if (!row || typeof row !== 'object' || typeof row.id !== 'string' || !row.id) return []
    const attempt = typeof row.attempt === 'number' && Number.isSafeInteger(row.attempt) && row.attempt >= 0 ? row.attempt : null
    const started = typeof row.started_at === 'string' ? new Date(row.started_at) : null
    const label = typeof row.label === 'string' && row.label ? row.label : attempt !== null
      ? t('training_core.log.attemptLabel', '运行 #{attempt}', { attempt })
      : started && Number.isFinite(started.getTime()) ? started.toLocaleString() : ''
    return [{ id: row.id, label }]
  })
  const seen = new Set(options.map(option => option.id))
  for (const record of records.value) {
    if (record.executionId && !seen.has(record.executionId)) {
      seen.add(record.executionId); options.push({ id: record.executionId, label: '' })
    }
  }
  return options
})
watch([() => props.jobId, executionOptions], () => {
  if (selectedExecution.value && !executionOptions.value.some(row => row.id === selectedExecution.value)) selectedExecution.value = ''
})
function snapshotFor(stream?: string): LogPage {
  return {
    items: currentLogLines(visibleRecords.value, props.jobId, stream),
    nextCursor: !props.compact && hasOlder.value ? 'older' : null,
    coverage: logCoverage(viewerCoverage.value), history: logHistory(viewerHistory.value),
    epoch: 'tail', asOf: new Date().toISOString(),
  }
}
async function queryBusinessPage(url: string, signal: AbortSignal): Promise<LogPage> {
  if (!httpClient || accessError.value || signal.aborted) throw new DOMException('Inactive log query', 'AbortError')
  const id = props.jobId
  try {
    const response = await httpClient.get<unknown>(url, { signal, timeout: 30000, suppressErrorToast: true })
    if (signal.aborted || props.jobId !== id || accessError.value) throw new DOMException('Inactive log query', 'AbortError')
    return parseBusinessLogPage(unwrapTrainingApiPayload(response))
  } catch (error: unknown) {
    if (!signal.aborted && props.jobId === id) rejectAccess(error)
    throw error
  }
}
const businessLogSource: LogSource = {
  async page(query, signal) {
    if (query.direction === 'older') await loadOlder()
    if (signal.aborted || accessError.value) throw new DOMException('Inactive log query', 'AbortError')
    return snapshotFor(query.stream)
  },
  subscribe(onEvent, filter) {
    const id = props.jobId
    const execution = selectedExecution.value
    let active = true
    const publish = () => {
      if (!active || props.jobId !== id || execution !== selectedExecution.value) return
      if (accessError.value) { onEvent({ type: 'revoked' }); return }
      const page = snapshotFor(filter?.stream)
      onEvent({ type: 'snapshot', lines: page.items, nextCursor: page.nextCursor, coverage: page.coverage, history: page.history })
    }
    const stop = watch([visibleRecords, hasOlder, viewerCoverage, viewerHistory, accessError], publish, { flush: 'post' })
    return () => { active = false; stop() }
  },
  async search(query, signal, onUpdate) {
    if (!httpClient) throw new Error('Missing training log client')
    const id = props.jobId
    try {
      return await searchTrainingLogs({ http: httpClient, jobId: id, executionId: selectedExecution.value || undefined, query, signal, onUpdate })
    } catch (error: unknown) {
      if (!signal.aborted && props.jobId === id) rejectAccess(error)
      throw error
    }
  },
  context(position, signal) {
    return queryBusinessPage(trainingEndpoints.jobs.logContext(props.jobId, { exec_handle_id: position.executionId, stream: position.stream, byte_start: position.byteStart ?? position.lineStart, refresh_index: position.refreshIndex, before: position.before, after: position.after }), signal)
  },
  async export(filter, signal) {
    if (signal.aborted) return
    await exportLogs(filter.stream === 'stderr' || filter.stream === 'stdout' ? filter.stream : 'all', signal)
  },
}
function onBusinessViewerError(error: { code: string }): void {
  if (error.code === 'ACCESS_REVOKED' && !accessError.value) rejectAccess({ response: { status: 403 } })
}
const stderrCount = computed(() => visibleRecords.value.filter(r => r.stream === 'stderr').length)
const prepCount = computed(() => visibleRecords.value.filter(r => r.preparation).length)
const hasActiveFilter = computed(() => !props.compact && (Boolean((searchQuery.value || '').trim()) || streamFilter.value !== 'all'))
const displayedRecords = computed<JobLogLine[]>(() => {
  if (props.compact) return visibleRecords.value
  const keyword = (searchQuery.value || '').trim().toLowerCase()
  const filter = streamFilter.value
  if (!keyword && filter === 'all') return visibleRecords.value
  return visibleRecords.value.filter(record => {
    if (filter === 'stderr' && record.stream !== 'stderr') return false
    if (filter === 'prep' && !record.preparation) return false
    if (keyword && !record.text.toLowerCase().includes(keyword)) return false
    return true
  })
})
const exportLines = computed(() => currentRecords.value.map(record =>
  record.preparation ? formatPreparationLog(record.text, t) : record.text))
const visibleLines = computed(() => visibleRecords.value.map(record => record.text))
const displayedLines = computed(() => displayedRecords.value.map(record => record.text))
const retrying = computed(() => loading.value || status.value === 'connecting')
const streamFailed = computed(() => status.value === 'failed' || status.value === 'reconnecting')
const showEmpty = computed(() => (
  visibleLines.value.length === 0 && !accessError.value && !historyFailed.value && !streamFailed.value
  && (cleared.value || (!loading.value && status.value !== 'connecting'))
  && (!props.finished || currentRecords.value.length === 0)
))
const errorText = computed(() => accessError.value
  ? t(accessError.value === 'denied' ? 'training_core.jobDetail.accessDenied' : 'training_core.jobDetail.notFound')
  : historyFailed.value ? t('training_core.log.errors.historyFailed') : t('training_core.log.errors.ticketFailed'))
function resetFilters(): void {
  searchQuery.value = ''
  streamFilter.value = 'all'
}
watch(paused, value => { if (value) frozenLines.value = [...records.value] })
watch(() => props.jobId, () => { cancelActiveExport(); paused.value = false; following.value = true; lastScrollTop = 0; touchStartY = null; frozenLines.value = []; copyState.value = 'idle'; exportWarning.value = ''; resetFilters() }, { flush: 'sync' })
watch(accessError, value => { if (value) { cancelActiveExport(); paused.value = false; following.value = true; lastScrollTop = 0; touchStartY = null; frozenLines.value = []; copyState.value = 'idle'; exportWarning.value = ''; resetFilters() } }, { flush: 'sync' })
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
  const scrollingUp = box.scrollTop < lastScrollTop
  lastScrollTop = box.scrollTop
  following.value = box.scrollHeight - box.scrollTop - box.clientHeight <= 24
  if (scrollingUp && box.scrollTop <= 120 && !olderFailed.value) requestOlder()
}
function requestAtTop(): void {
  if (logBox.value && logBox.value.scrollTop <= 120 && !olderFailed.value) requestOlder()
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
function jumpToLatest(): void {
  following.value = true
  scrollToLatest()
}
function scrollToLatest(): void {
  if (!paused.value && following.value && logBox.value) {
    logBox.value.scrollTop = logBox.value.scrollHeight
    lastScrollTop = logBox.value.scrollTop
  }
}
function findLineElement(box: HTMLElement, key: string): HTMLElement | null {
  const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
    ? CSS.escape(key)
    : key.replace(/["\\]/g, '\\$&')
  return box.querySelector<HTMLElement>(`[data-log-line-key="${escaped}"]`)
}
watch(displayedRecords, (nextRecords, prevRecords) => {
  const box = logBox.value
  const epoch = scrollEpoch
  const prevScrollHeight = box?.scrollHeight ?? 0
  const prevFirstKey = prevRecords?.[0]?.key
  const nextFirstKey = nextRecords[0]?.key
  const prepended = prevFirstKey !== undefined && nextFirstKey !== undefined && nextFirstKey !== prevFirstKey && nextRecords.some(r => r.key === prevFirstKey)
  const top = box?.getBoundingClientRect().top ?? 0
  let key: string | undefined
  let offset = 0
  if (box && !following.value && !paused.value) {
    const nodes = box.querySelectorAll<HTMLElement>('[data-log-line-key]')
    let low = 0
    let high = nodes.length - 1
    let found: HTMLElement | undefined
    while (low <= high) {
      const mid = (low + high) >>> 1
      const el = nodes[mid]!
      if (el.getBoundingClientRect().bottom > top) {
        found = el
        high = mid - 1
      } else {
        low = mid + 1
      }
    }
    if (found) {
      key = found.dataset.logLineKey
      offset = found.getBoundingClientRect().top - top
    }
  }
  void nextTick(() => {
    updateScrollable()
    if (paused.value) return
    if (following.value) { scrollToLatest(); return }
    if (!box || box !== logBox.value) return
    if (epoch === scrollEpoch && key) {
      const match = findLineElement(box, key)
      if (match) {
        box.scrollTop += match.getBoundingClientRect().top - box.getBoundingClientRect().top - offset
        lastScrollTop = box.scrollTop
        return
      }
    }
    if (prepended) {
      const delta = box.scrollHeight - prevScrollHeight
      if (delta > 0) {
        box.scrollTop += delta
        lastScrollTop = box.scrollTop
      }
    }
  })
})
watch(logBox, box => {
  logResizeObserver?.disconnect()
  logResizeObserver = null
  lastScrollTop = box?.scrollTop ?? 0
  updateScrollable()
  if (!box || typeof ResizeObserver === 'undefined') return
  logResizeObserver = new ResizeObserver(() => { if (logBox.value === box) { updateScrollable(); scrollToLatest() } })
  logResizeObserver.observe(box)
}, { flush: 'post' })
onBeforeUnmount(() => { copyGeneration++; cancelActiveExport(); logResizeObserver?.disconnect() })
function clearLogs(): void { following.value = true; lastScrollTop = 0; touchStartY = null; clear(); frozenLines.value = []; copyState.value = 'idle'; resetFilters() }
async function copyLogs(): Promise<void> {
  const source = props.compact ? visibleLines.value : displayedLines.value
  if (!source.length) return
  const serial = copyGeneration
  try {
    await navigator.clipboard.writeText(source.join('\n'))
    if (serial === copyGeneration) copyState.value = 'copied'
  } catch { if (serial === copyGeneration) copyState.value = 'failed' }
}
watch(displayedLines, () => { copyGeneration++; copyState.value = 'idle' }, { flush: 'sync' })
function openFullLogs(): void { void router.push({ path: route.path, query: { ...route.query, tab: 'logs' }, hash: route.hash }) }
function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob), link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}
async function exportLogs(stream: 'stdout' | 'stderr' | 'all' = 'all', externalSignal?: AbortSignal): Promise<void> {
  if (exporting.value || accessError.value || (exportLines.value.length === 0 && !hasOlder.value)) return
  const targetJobId = props.jobId
  const filename = `job-${targetJobId.replace(/[^A-Za-z0-9._-]+/g, '-') || 'logs'}-logs.txt`
  exportWarning.value = ''
  if (!httpClient || !targetJobId) {
    exportWarning.value = t('training_core.log.errors.exportFailed', '全量日志导出失败，请重试。')
    return
  }
  const gen = ++exportGeneration
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (externalSignal?.aborted) return
  externalSignal?.addEventListener('abort', abort, { once: true })
  exportController = controller
  exporting.value = true
  const current = () => gen === exportGeneration && props.jobId === targetJobId && !controller.signal.aborted && !accessError.value
  try {
    const response = await httpClient.get<unknown>(
      trainingEndpoints.jobs.exportLogs(targetJobId, stream),
      { responseType: 'blob', timeout: 120000, suppressErrorToast: true, signal: controller.signal },
    )
    if (!current()) return
    if (!(response instanceof Blob) || !response.type.toLowerCase().startsWith('text/plain')) {
      throw new Error('Invalid log export response')
    }
    triggerBlobDownload(response, filename)
  } catch (error: unknown) {
    if (!current()) return
    if (!rejectAccess(error)) {
      exportWarning.value = t('training_core.log.errors.exportFailed', '全量日志导出失败，请重试。')
    }
  } finally {
    externalSignal?.removeEventListener('abort', abort)
    if (gen === exportGeneration) {
      if (exportController === controller) exportController = null
      exporting.value = false
    }
  }
}
</script>

<style scoped>
.training-business-log { min-width: 0; --training-log-background: #0f172a; --training-log-foreground: #e7edf5; }
.training-business-log :deep(.tlv-scroller) { background: var(--training-log-background); color: var(--training-log-foreground); }
.training-business-log :deep(.tlv-stream-stderr) { color: #fca5a5; }
.training-business-log :deep(.tlv-kind-stage) { color: #93c5fd; }
.training-business-log :deep(.tenon-log-viewer) { height: max(360px, min(60vh, 760px)); }
.training-business-log--compact :deep(.tenon-log-viewer) { height: 240px; }
.training-business-log__executions { max-width: 12rem; padding: 3px 8px; border: 1px solid rgba(128,128,128,.35); border-radius: 4px; background: transparent; color: inherit; }
.training-log-tail {
  display: grid;
  gap: 0;
  min-width: 0;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  --training-log-background: #0f172a;
  --training-log-header-bg: #162235;
  --training-log-foreground: #e7edf5;
  --training-log-gutter: rgba(148, 163, 184, 0.45);
}

.v-theme--dark .training-log-tail {
  --training-log-background: #0d131f;
  --training-log-header-bg: #151e2f;
  --training-log-foreground: rgb(var(--v-theme-on-surface));
}

.training-log-tail__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  min-height: 50px;
  padding: 8px 12px 8px 14px;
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

.training-log-tail__filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-inline-size: 0;
  flex: 1 1 260px;
}

.training-log-tail__search {
  flex: 0 1 220px;
  min-inline-size: 150px;
  max-inline-size: 240px;
}

.training-log-tail__stream-pills {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.training-log-tail__pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border: 1px solid rgba(var(--v-border-color), 0.18);
  border-radius: 999px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.76);
  font-size: 0.75rem;
  line-height: 1.4;
  cursor: pointer;
}

.training-log-tail__pill:hover {
  background: rgba(var(--v-theme-on-surface), 0.05);
}

.training-log-tail__pill:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.training-log-tail__pill--active {
  border-color: rgba(var(--v-theme-primary), 0.48);
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.training-log-tail__pill--error.training-log-tail__pill--active {
  border-color: rgba(var(--v-theme-error), 0.48);
  background: rgba(var(--v-theme-error), 0.12);
  color: rgb(var(--v-theme-error));
}

.training-log-tail__pill-count {
  font-size: 0.6875rem;
  opacity: 0.78;
  font-variant-numeric: tabular-nums;
}

.training-log-tail__match-count {
  font-size: 0.75rem;
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-variant-numeric: tabular-nums;
}

.training-log-tail__actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.training-log-tail__live-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-success), 0.12);
  color: rgb(var(--v-theme-success));
  font-size: 0.75rem;
  font-weight: 500;
}

.training-log-tail__live-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.training-log-tail__btn {
  text-transform: none;
  letter-spacing: 0;
  font-weight: 500;
}

.training-log-tail__btn:not(.text-error):not(.text-primary) {
  color: rgba(var(--v-theme-on-surface), 0.78) !important;
}

.training-log-tail__btn:not(.text-error):hover:not(:disabled) {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.training-log-tail__viewport {
  position: relative;
  display: flex;
  flex-direction: column;
  min-inline-size: 0;
  background: var(--training-log-background);
}

/* Reserve the reading area before the first log arrives. The full log pane
   scrolls internally and does not expand with the number of lines. */
.training-log-tail:not(.training-log-tail--compact) .training-log-tail__viewport {
  block-size: clamp(18rem, 65vh, 46rem);
  block-size: clamp(18rem, 65dvh, 46rem);
}

.training-log-tail__older-bar {
  flex: 0 0 auto;
  display: flex;
  justify-content: center;
  padding: 5px 12px;
  background: var(--training-log-header-bg);
  border-bottom: 1px solid rgba(148, 163, 184, 0.14);
}

.training-log-tail__older-btn {
  color: #93c5fd !important;
  text-transform: none;
  letter-spacing: 0;
  font-weight: 500;
}

.training-log-tail__content {
  background: var(--training-log-background);
  color: var(--training-log-foreground);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
  line-height: 1.6;
  padding: 10px 0;
  margin: 0;
  min-block-size: 0;
  overflow: auto;
  overflow-anchor: none;
  scroll-padding-top: 12px;
  scrollbar-width: thin;
  white-space: pre-wrap;
  word-break: break-word;
  counter-reset: log-line;
}

.training-log-tail__content--nowrap {
  white-space: pre;
  word-break: normal;
}

.training-log-tail__content--paused {
  color: color-mix(in srgb, var(--training-log-foreground) 64%, transparent);
}

.training-log-tail__line {
  display: inline;
  counter-increment: log-line;
}

.training-log-tail:not(.training-log-tail--compact) .training-log-tail__content {
  flex: 1 1 0;
  scrollbar-gutter: stable;
  padding: 10px 14px 10px 5.4em;
}

.training-log-tail:not(.training-log-tail--compact) .training-log-tail__line::before {
  content: counter(log-line);
  display: inline-block;
  box-sizing: border-box;
  inline-size: 4.5em;
  margin-inline-start: -5.4em;
  margin-inline-end: 0.9em;
  padding-inline: 6px 8px;
  text-align: right;
  color: var(--training-log-gutter);
  border-inline-end: 1px solid rgba(148, 163, 184, 0.12);
  user-select: none;
}

.training-log-tail--compact .training-log-tail__content {
  min-height: 0;
  max-height: min(40dvh, 15rem);
  padding: 10px 14px;
}

.training-log-tail__line--stderr {
  color: #fca5a5;
  background: rgba(239, 68, 68, 0.1);
}

.training-log-tail__line--prep {
  color: #93c5fd;
}

.training-log-tail__jump-bottom {
  position: absolute;
  inset-block-end: 14px;
  inset-inline-end: 18px;
  z-index: 2;
  text-transform: none;
  letter-spacing: 0;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.35);
}

.training-log-tail__filter-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 220px;
  padding: 24px;
  background: var(--training-log-background);
  color: rgba(231, 237, 245, 0.72);
  font-size: 13px;
}

.training-log-tail:not(.training-log-tail--compact) .training-log-tail__filter-empty,
.training-log-tail:not(.training-log-tail--compact) .training-log-tail__empty {
  flex: 1 1 0;
  min-block-size: 0;
}

.training-log-tail--compact .training-log-tail__toolbar {
  min-height: 48px;
  padding: 4px 12px 4px 16px;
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
