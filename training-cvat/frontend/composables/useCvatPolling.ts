import { onMounted, onUnmounted } from 'vue'

export interface CvatPollingOptions {
  baseDelayMs?: number
  maxDelayMs?: number
  onInactive?: () => void
}

/**
 * CVAT 导入状态的共享、可取消轮询。
 *
 * 仅在调用方确认导入仍处于非终态时安排下一次刷新。间隔按指数退避，
 * 页面不可见或组件卸载时取消（并允许调用方 abort 当前 HTTP 请求），
 * 同一个实例不会并发执行刷新。
 */
export function useCvatPolling(
  refresh: () => Promise<void>,
  options: CvatPollingOptions = {},
) {
  const baseDelayMs = options.baseDelayMs ?? 5_000
  const maxDelayMs = options.maxDelayMs ?? 30_000
  let timer: ReturnType<typeof setTimeout> | null = null
  let destroyed = false
  let inFlight = false
  let attempt = 0

  function isVisible(): boolean {
    return typeof document === 'undefined' || document.visibilityState === 'visible'
  }

  function cancel(): void {
    if (!timer) return
    clearTimeout(timer)
    timer = null
  }

  function reset(): void {
    attempt = 0
    cancel()
  }

  function schedule(active: boolean): void {
    cancel()
    if (!active || destroyed || !isVisible()) return
    const delay = Math.min(baseDelayMs * (2 ** attempt), maxDelayMs)
    attempt = Math.min(attempt + 1, 30)
    timer = setTimeout(() => {
      timer = null
      void refreshOnce()
    }, delay)
  }

  async function refreshOnce(): Promise<void> {
    if (destroyed || !isVisible() || inFlight) return
    inFlight = true
    try {
      await refresh()
    } finally {
      inFlight = false
    }
  }

  function refreshNow(): void {
    reset()
    void refreshOnce()
  }

  function onVisibilityChange(): void {
    if (!isVisible()) {
      cancel()
      options.onInactive?.()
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

  return { cancel, refreshNow, reset, schedule }
}
