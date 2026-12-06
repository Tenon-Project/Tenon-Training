import { computed, type ComputedRef } from 'vue'
import { useRoute, useRouter } from 'vue-router'

export function useTrainingDetailSelection(key: string, availableIds: ComputedRef<readonly string[]>) {
  const route = useRoute()
  const router = useRouter()
  const selectedId = computed(() => {
    const value = route.query[key]
    return typeof value === 'string' && availableIds.value.includes(value) ? value : ''
  })

  async function select(id: string): Promise<void> {
    if (!availableIds.value.includes(id) || selectedId.value === id) return
    await router.push({ query: { ...route.query, [key]: id }, hash: route.hash })
  }

  async function close(): Promise<void> {
    if (!(key in route.query)) return
    const query = { ...route.query }
    delete query[key]
    await router.push({ query, hash: route.hash })
  }

  return { selectedId, select, close }
}
