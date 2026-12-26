import { computed, ref, watch, type Ref } from 'vue'

import { trainingEndpoints } from './trainingEndpoints.ts'
import { useJobTelemetryStream } from './useJobTelemetryStream.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingPolling } from './useTrainingPolling.ts'

/** 单个资源采样点（整机曲线与任务曲线共用形状）。 */
export interface JobResourcePoint {
  timestamp: string
  ts: number
  cpu_usage: number | null
  cpu_usage_percent?: number | null
  cpu_used_cores?: number | null
  cpu_over_capacity?: boolean | null
  memory_used: number | null
  memory_total: number | null
  memory_usage: number | null
  disk_read_bytes?: number | null
  disk_write_bytes?: number | null
  network_rx_bytes?: number | null
  network_tx_bytes?: number | null
}

/** 加速器采样点，按 accelerator_id 区分设备。 */
export interface JobAcceleratorPoint {
  accelerator_id: string
  label: string
  timestamp: string
  ts: number
  gpu_util: number | null
  memory_used: number | null
  memory_total: number | null
  memory_usage: number | null
  temperature: number | null
  power_usage: number | null
}

/** 各段曲线的归因粒度。 */
export interface JobResourcePrecision {
  node: 'node' | 'none'
  accelerator: 'process' | 'allocated_device' | 'none'
  task: 'container' | 'process' | 'cgroup' | 'none'
}

export interface JobResourceSeries {
  job_id: string
  start_ts: number
  end_ts: number
  interval: string
  node_series: JobResourcePoint[]
  accelerator_series: JobAcceleratorPoint[]
  task_series: JobResourcePoint[]
  task_cpu_capacity_cores?: number | null
  task_cpu_capacity_source?: 'dispatch_allocation' | null
  precision: JobResourcePrecision
  degraded: string[]
}

/** 时间范围预设，与后端 start_ts/end_ts 计算配合。 */
export type ResourceRangeKey = '1h' | '6h' | '24h' | 'all'

/** 聚合采样粒度预设。 */
export type ResourceIntervalKey = '1s' | '5s' | '15s' | '1m' | '5m'

const RANGE_MS: Record<Exclude<ResourceRangeKey, 'all'>, number> = {
  '1h': 60 * 60 * 1000,
  '6h': 6 * 60 * 60 * 1000,
  '24h': 24 * 60 * 60 * 1000,
}

/** 空序列，供加载与失败态复用，避免模板里出现 undefined。 */
const EMPTY_SERIES: JobResourceSeries = {
  job_id: '',
  start_ts: 0,
  end_ts: 0,
  interval: '1s',
  node_series: [],
  accelerator_series: [],
  task_series: [],
  precision: { node: 'none', accelerator: 'none', task: 'none' },
  degraded: [],
}

/**
 * 训练任务运行期资源曲线加载与轮询。
 *
 * 仅在任务处于活跃态时轮询；终态任务加载一次后停止，避免无意义的
 * 周期请求。页面不可见时轮询会自动暂停（由 useTrainingPolling 处理）。
 */
export function useJobResourceSeries(
  jobId: Ref<string>,
  isActive: Ref<boolean>,
) {
  const { apiCall, httpClient } = useTrainingApi()

  const series = ref<JobResourceSeries>(EMPTY_SERIES)
  const loading = ref(false)
  const loadError = ref('')
  const range = ref<ResourceRangeKey>('all')
  const interval = ref<ResourceIntervalKey>('1s')
  let controller: AbortController | null = null
  let pendingSseRefresh = false

  const hasData = computed(
    () =>
      series.value.accelerator_series.length > 0 ||
      series.value.task_series.length > 0,
  )

  const isDegraded = computed(() => series.value.degraded.length > 0)

  /** 把时间范围预设换算为后端可接受的毫秒时间戳。
   *
   * 活跃任务以当前时间为终点；终态任务以任务自己的结束时间为终点，
   * 否则查看历史任务时窗口会与任务区间完全不重叠。
   */
  function rangeParams(): Record<string, string | number> {
    const params: Record<string, string | number> = { interval: interval.value }
    if (range.value === 'all') return params
    const windowMs = RANGE_MS[range.value]
    const end = isActive.value || series.value.end_ts <= 0
      ? Date.now()
      : series.value.end_ts
    return { ...params, start_ts: Math.floor(end - windowMs), end_ts: Math.floor(end) }
  }

  async function load(activeController: AbortController): Promise<void> {
    const id = jobId.value
    const { signal } = activeController
    if (!id || !httpClient) {
      if (controller === activeController) loading.value = false
      return
    }
    loading.value = true
    loadError.value = ''
    try {
      const result = await apiCall<JobResourceSeries>(
        client =>
          client.get<JobResourceSeries>(
            trainingEndpoints.jobs.resourceSeries(id, rangeParams()),
            { signal },
          ),
        { silent: true },
      )
      if (result && !signal.aborted && controller === activeController && id === jobId.value) {
        series.value = normalizeSeries(result)
      }
    } catch (error) {
      if (signal.aborted || controller !== activeController || id !== jobId.value) return
      loadError.value = String(
        (error as { message?: string } | null)?.message || '',
      )
    } finally {
      if (controller === activeController) {
        loading.value = false
        if (pendingSseRefresh) {
          pendingSseRefresh = false
          if (isActive.value && id === jobId.value) {
            void fetchOnce()
          }
        }
      }
    }
  }

  async function fetchOnce(): Promise<void> {
    pendingSseRefresh = false
    controller?.abort()
    const nextController = new AbortController()
    controller = nextController
    await load(nextController)
  }

  function requestSseRefresh(): void {
    if (loading.value) {
      pendingSseRefresh = true
      return
    }
    void fetchOnce()
  }

  const telemetryStream = useJobTelemetryStream(
    jobId,
    isActive,
    ['resource'],
    requestSseRefresh,
  )

  let fallbackScheduled = false

  const polling = useTrainingPolling(
    async () => {
      fallbackScheduled = false
      await fetchOnce()
      // 终态任务只取一次；活跃任务仅在 SSE 未连通时降级按退避节奏轮询。
      if (isActive.value && telemetryStream.status.value !== 'open') {
        fallbackScheduled = true
        polling.schedule(true)
      }
    },
    {
      baseDelayMs: 1_000,
      maxDelayMs: 5_000,
      onInactive: () => {
        fallbackScheduled = false
        controller?.abort()
      },
    },
  )

  watch([telemetryStream.status, loading], ([nextStatus, isLoading]) => {
    if (nextStatus === 'open') {
      fallbackScheduled = false
      polling.cancel()
    } else if (
      isActive.value &&
      jobId.value &&
      !fallbackScheduled &&
      !isLoading &&
      (nextStatus === 'failed' || nextStatus === 'reconnecting')
    ) {
      fallbackScheduled = true
      polling.schedule(true)
    }
  })

  /** 首次进入或切换任务时立即加载；活跃任务优先走 SSE，失败时自动降级轮询。 */
  function start(): void {
    series.value = EMPTY_SERIES
    fallbackScheduled = false
    polling.restart()
  }

  /** 手动刷新：重置退避并立即取数。 */
  function refresh(): void {
    fallbackScheduled = false
    polling.restart()
  }

  /** 切换时间范围或聚合粒度后重新加载。 */
  function reload(): void {
    fallbackScheduled = false
    polling.restart()
  }

  return {
    series,
    loading,
    loadError,
    range,
    interval,
    hasData,
    isDegraded,
    streamStatus: telemetryStream.status,
    start,
    refresh,
    reload,
    stop: () => {
      pendingSseRefresh = false
      fallbackScheduled = false
      polling.cancel()
      telemetryStream.close()
    },
  }
}

/** 归一后端响应，容忍缺字段的历史数据，避免模板访问 undefined。 */
function normalizeSeries(payload: JobResourceSeries): JobResourceSeries {
  return {
    job_id: String(payload?.job_id || ''),
    start_ts: Number(payload?.start_ts || 0),
    end_ts: Number(payload?.end_ts || 0),
    interval: String(payload?.interval || '1s'),
    node_series: [],
    accelerator_series: ['process', 'allocated_device'].includes(payload?.precision?.accelerator) && Array.isArray(payload?.accelerator_series)
      ? payload.accelerator_series
      : [],
    task_series: ['process', 'container', 'cgroup'].includes(payload?.precision?.task) && Array.isArray(payload?.task_series) ? payload.task_series : [],
    task_cpu_capacity_cores: payload?.task_cpu_capacity_source === 'dispatch_allocation' &&
      typeof payload.task_cpu_capacity_cores === 'number' && Number.isFinite(payload.task_cpu_capacity_cores) &&
      payload.task_cpu_capacity_cores > 0 ? payload.task_cpu_capacity_cores : null,
    task_cpu_capacity_source: payload?.task_cpu_capacity_source === 'dispatch_allocation' ? 'dispatch_allocation' : null,
    precision: {
      node: 'none',
      accelerator:
        payload?.precision?.accelerator === 'process'
          ? 'process'
          : payload?.precision?.accelerator === 'allocated_device'
            ? 'allocated_device'
            : 'none',
      task:
        payload?.precision?.task === 'container'
          ? 'container'
          : payload?.precision?.task === 'cgroup'
            ? 'cgroup'
          : payload?.precision?.task === 'process'
            ? 'process'
            : 'none',
    },
    degraded: Array.isArray(payload?.degraded) ? payload.degraded : [],
  }
}