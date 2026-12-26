import { onMounted, onUnmounted } from 'vue'

export interface TrainingPollingOptions {
  baseDelayMs?: number
  maxDelayMs?: number
  onInactive?: () => void
}

/**
 * 训练详情等短暂状态的共享、可取消轮询。
 *
 * 调用方必须在资源仍处于非终态时显式安排下一次刷新。间隔按指数退避；
 * 页面不可见、组件卸载或调用方停止轮询时会取消等待，并允许调用方中止
 * 正在进行的 HTTP 请求。同一个实例不会并发执行刷新。
 */
export function useTrainingPolling(
  refresh: () => Promise<void>,
  options: TrainingPollingOptions = {},
) {
  const baseDelayMs = options.baseDelayMs ?? 5_000
  const maxDelayMs = options.maxDelayMs ?? 60_000
  let timer: ReturnType<typeof setTimeout> | null = null
  let destroyed = false
  let inFlight = false
  let active = false
  let attempt = 0
  let generation = 0
  let wasHidden = !isVisible()

  function isVisible(): boolean {
    return typeof document === 'undefined' || document.visibilityState === 'visible'
  }

  function clearTimer(): void {
    if (!timer) return
    clearTimeout(timer)
    timer = null
  }

  function cancel(): void {
    active = false
    clearTimer()
  }

  function reset(): void {
    attempt = 0
    clearTimer()
  }

  function schedule(shouldPoll: boolean, delayOverrideMs?: number): void {
    clearTimer()
    active = shouldPoll
    if (!shouldPoll || destroyed || !isVisible()) return
    const delay = delayOverrideMs !== undefined ? delayOverrideMs : Math.min(baseDelayMs * (2 ** attempt), maxDelayMs)
    attempt = Math.min(attempt + 1, 30)
    timer = setTimeout(() => {
      timer = null
      void refreshOnce()
    }, delay)
  }

  async function refreshOnce(): Promise<void> {
    if (destroyed || !active || !isVisible() || inFlight) return
    const requestGeneration = generation
    inFlight = true
    try {
      await refresh()
    } finally {
      if (requestGeneration === generation) inFlight = false
    }
  }

  function refreshNow(): void {
    if (!active) return
    attempt = 0
    clearTimer()
    void refreshOnce()
  }

  function restart(): void {
    if (destroyed) return
    options.onInactive?.()
    generation += 1
    inFlight = false
    active = true
    reset()
    void refreshOnce()
  }

  function onVisibilityChange(): void {
    if (!isVisible()) {
      wasHidden = true
      clearTimer()
      options.onInactive?.()
      return
    }
    if (wasHidden) {
      wasHidden = false
      // 旧请求可能尚未响应 abort；新一代轮询不能等待旧 Promise。
      if (active) restart()
      return
    }
    refreshNow()
  }

  onMounted(() => {
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange)
  })
  onUnmounted(() => {
    destroyed = true
    cancel()
    options.onInactive?.()
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
  })

  return { cancel, refreshNow, reset, schedule, restart }
}
