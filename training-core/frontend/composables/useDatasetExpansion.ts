import { nextTick, onUnmounted, ref, watch, type Ref } from 'vue'

export function useDatasetExpansion(availableIds: Readonly<Ref<string[]>>) {
  const activeIds = ref<string[]>([])
  const renderedIds = ref<string[]>([])
  const visibleIds = ref<string[]>([])
  const pending = new Map<string, number>()
  let destroyed = false
  function cancel(id: string): void {
    const frame = pending.get(id)
    if (frame !== undefined) cancelAnimationFrame(frame)
    pending.delete(id)
  }
  function toggle(id: string): void {
    if (!availableIds.value.includes(id)) return
    if (activeIds.value.includes(id)) {
      cancel(id)
      activeIds.value = activeIds.value.filter(value => value !== id)
      if (!visibleIds.value.includes(id)) renderedIds.value = renderedIds.value.filter(value => value !== id)
      visibleIds.value = visibleIds.value.filter(value => value !== id)
    }
    else {
      activeIds.value = [...activeIds.value, id]
      if (!renderedIds.value.includes(id)) renderedIds.value = [...renderedIds.value, id]
      void nextTick(() => {
        if (destroyed || !activeIds.value.includes(id)) return
        cancel(id)
        pending.set(id, requestAnimationFrame(() => {
          pending.set(id, requestAnimationFrame(() => {
            pending.delete(id)
            if (!destroyed && activeIds.value.includes(id) && !visibleIds.value.includes(id)) visibleIds.value = [...visibleIds.value, id]
          }))
        }))
      })
    }
  }
  function afterLeave(id: string): void {
    if (!activeIds.value.includes(id)) renderedIds.value = renderedIds.value.filter(value => value !== id)
  }
  function reset(): void {
    for (const id of pending.keys()) cancel(id)
    activeIds.value = []; renderedIds.value = []; visibleIds.value = []
  }
  function settle(): void { renderedIds.value = renderedIds.value.filter(id => activeIds.value.includes(id)) }
  watch(availableIds, ids => {
    activeIds.value = activeIds.value.filter(id => ids.includes(id))
    renderedIds.value = renderedIds.value.filter(id => ids.includes(id))
    visibleIds.value = visibleIds.value.filter(id => ids.includes(id))
    for (const id of pending.keys()) if (!ids.includes(id)) cancel(id)
  }, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { activeIds, renderedIds, visibleIds, toggle, afterLeave, reset, settle }
}
