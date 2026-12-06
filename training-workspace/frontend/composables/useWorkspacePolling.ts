import { onMounted, onUnmounted } from 'vue'

export interface WorkspacePollingOptions {
  baseDelayMs?: number
  maxDelayMs?: number
  onInactive?: () => void
}

/**
 * 用于工作区短暂状态的共享、可取消轮询。
 *
 * 轮询只在调用方声明资源仍处于过渡状态时排队；间隔指数退避，页面不可见或
 * 组件卸载时取消，并确保同一实例不会并发发起刷新请求。
 */
export function useWorkspacePolling(
  refresh: () => Promise<void>,
  options: WorkspacePollingOptions = {},
) {
  const baseDelayMs = options.baseDelayMs ?? 1_000
  const maxDelayMs = options.maxDelayMs ?? 15_000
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
    if (destroyed || !isVisible()) return
    if (inFlight) {
      schedule(true)
      return
    }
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
