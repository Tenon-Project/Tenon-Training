import { onBeforeUnmount, onMounted, readonly, shallowRef } from 'vue'

export function useWorkspaceClock() {
  const nowMs = shallowRef(Date.now())
  let timer: ReturnType<typeof setInterval> | null = null

  function stop() {
    if (timer) clearInterval(timer)
    timer = null
  }

  function sync() {
    stop()
    nowMs.value = Date.now()
    if (document.visibilityState === 'visible') {
      timer = setInterval(() => {
        nowMs.value = Date.now()
      }, 1_000)
    }
  }

  onMounted(() => {
    document.addEventListener('visibilitychange', sync)
    sync()
  })
  onBeforeUnmount(() => {
    stop()
    document.removeEventListener('visibilitychange', sync)
  })

  return readonly(nowMs)
}
