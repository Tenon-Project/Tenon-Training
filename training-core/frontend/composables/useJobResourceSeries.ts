import { computed, ref, type Ref } from 'vue'

import { trainingEndpoints } from './trainingEndpoints.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingPolling } from './useTrainingPolling.ts'

/** 单个资源采样点（整机曲线与任务曲线共用形状）。 */
export interface JobResourcePoint {
  timestamp: string
  ts: number
  cpu_usage: number | null
  memory_used: number | null
  memory_total: number | null
  memory_usage: number | null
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
  task: 'container' | 'process' | 'none'
}

export interface JobResourceSeries {
  job_id: string
  start_ts: number
  end_ts: number
  interval: string
  node_series: JobResourcePoint[]
  accelerator_series: JobAcceleratorPoint[]
  task_series: JobResourcePoint[]
  precision: JobResourcePrecision
  degraded: string[]
}

/** 时间范围预设，与后端 start_ts/end_ts 计算配合。 */
export type ResourceRangeKey = '1h' | '6h' | '24h' | 'all'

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
  interval: '1m',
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
  const interval = ref<'1m' | '5m'>('1m')
  let controller: AbortController | null = null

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

  async function load(signal?: AbortSignal): Promise<void> {
    const id = jobId.value
    if (!id || !httpClient) return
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
      if (result && !signal?.aborted && id === jobId.value) series.value = normalizeSeries(result)
    } catch (error) {
      loadError.value = String(
        (error as { message?: string } | null)?.message || '',
      )
    } finally {
      loading.value = false
    }
  }

  const polling = useTrainingPolling(
    async () => {
      controller?.abort()
      controller = new AbortController()
      await load(controller.signal)
      // 终态任务只取一次；活跃任务继续按退避节奏刷新。
      if (isActive.value) polling.schedule(true)
    },
    { baseDelayMs: 20_000, maxDelayMs: 60_000, onInactive: () => controller?.abort() },
  )

  /** 首次进入或切换任务时立即加载；活跃任务随后自动轮询。 */
  function start(): void {
    series.value = EMPTY_SERIES
    polling.restart()
  }

  /** 手动刷新：重置退避并立即取数。 */
  function refresh(): void {
    polling.restart()
  }

  /** 切换时间范围或聚合粒度后重新加载。 */
  function reload(): void {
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
    start,
    refresh,
    reload,
    stop: polling.cancel,
  }
}

/** 归一后端响应，容忍缺字段的历史数据，避免模板访问 undefined。 */
function normalizeSeries(payload: JobResourceSeries): JobResourceSeries {
  return {
    job_id: String(payload?.job_id || ''),
    start_ts: Number(payload?.start_ts || 0),
    end_ts: Number(payload?.end_ts || 0),
    interval: String(payload?.interval || '1m'),
    node_series: [],
    accelerator_series: ['process', 'allocated_device'].includes(payload?.precision?.accelerator) && Array.isArray(payload?.accelerator_series)
      ? payload.accelerator_series
      : [],
    task_series: ['process', 'container'].includes(payload?.precision?.task) && Array.isArray(payload?.task_series) ? payload.task_series : [],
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
          : payload?.precision?.task === 'process'
            ? 'process'
            : 'none',
    },
    degraded: Array.isArray(payload?.degraded) ? payload.degraded : [],
  }
}