import { onUnmounted, ref, shallowRef, watch, type Ref } from 'vue'
import { parseProjectActivityPage } from './projectActivityPages.ts'
import { trainingApiErrorStatus, useTrainingApi } from './useTrainingApi.ts'

export function useProjectActivityPage<T extends { id: string }>(options: {
  projectId: Readonly<Ref<string>>
  permitted: Readonly<Ref<boolean>>
  endpoint: (projectId: string, page: number, pageSize: number, sortBy: string, descending: boolean) => string
  parseItem: (value: unknown, projectId: string) => T
}) {
  const { apiCall } = useTrainingApi()
  const items = shallowRef<T[]>([]), preview = shallowRef<T[]>([])
  const total = ref<number | null>(null), page = ref(1), pageSize = ref(10), loading = ref(false)
  const readState = ref<'available' | 'forbidden' | 'error'>('forbidden')
  const sortBy = ref(''), descending = ref(false)
  const requestedPage = ref(1)
  let serial = 0, destroyed = false, controller: AbortController | null = null
  let flight: { key: string; task: Promise<void> } | null = null
  function reset(): void {
    serial++; controller?.abort(); items.value = []; preview.value = []; total.value = null
    page.value = 1; requestedPage.value = 1; flight = null; sortBy.value = ''; descending.value = false; loading.value = false; readState.value = 'forbidden'
  }
  function load(
    targetPage = page.value,
    size = pageSize.value,
    sort = sortBy.value,
    desc = descending.value,
    background = false,
  ): Promise<void> {
    if (!Number.isSafeInteger(targetPage) || targetPage < 1 || ![5, 10, 25, 50, 100, 200].includes(size)) return Promise.resolve()
    const key = `${options.projectId.value}:${options.permitted.value}:${targetPage}:${size}:${sort}:${desc}:${background ? 'bg' : 'fg'}`
    if ((loading.value || background) && flight?.key === key) return flight.task
    requestedPage.value = targetPage
    const task = read(targetPage, size, sort, desc, background)
    flight = { key, task }
    void task.then(() => { if (flight?.task === task) flight = null })
    return task
  }
  async function read(
    requestedPage: number,
    requestedSize: number,
    requestedSort: string,
    requestedDescending: boolean,
    background = false,
  ): Promise<void> {
    controller?.abort(); const generation = ++serial, id = options.projectId.value, permitted = options.permitted.value
    const abort = new AbortController(); controller = abort
    const current = () => !destroyed && generation === serial && id === options.projectId.value && permitted === options.permitted.value
    if (!id || !permitted || destroyed) { reset(); return }
    if (!background) {
      loading.value = true
      items.value = []
    }
    page.value = requestedPage; pageSize.value = requestedSize
    sortBy.value = requestedSort; descending.value = requestedDescending
    try {
      const fetchPage = (targetPage: number, size: number, sort: string, desc: boolean) => apiCall<unknown>(c => c.get(options.endpoint(id, targetPage, size, sort, desc), { signal: abort.signal }), { silent: true })
      const needsPreview = preview.value.length === 0 && (requestedPage !== 1 || Boolean(requestedSort) || requestedSize < 10)
      const [value, previewPayload] = await Promise.all([fetchPage(requestedPage, requestedSize, requestedSort, requestedDescending), needsPreview ? fetchPage(1, 10, '', false) : Promise.resolve(null)])
      if (!current()) return
      const parsed = parseProjectActivityPage(value, requestedPage, requestedSize, item => options.parseItem(item, id))
      if (needsPreview) preview.value = parseProjectActivityPage(previewPayload, 1, 10, item => options.parseItem(item, id)).list
      if (parsed.page !== requestedPage && parsed.total > 0) { await read(parsed.page, requestedSize, requestedSort, requestedDescending, background); return }
      items.value = parsed.list; total.value = parsed.total; page.value = parsed.page; readState.value = 'available'
      if (requestedPage === 1 && !requestedSort && requestedSize >= 10) preview.value = parsed.list
    } catch (error: unknown) {
      if (!current() || background) return
      items.value = []; preview.value = []; total.value = null; readState.value = trainingApiErrorStatus(error) === 403 ? 'forbidden' : 'error'
    } finally { if (current() && !background) loading.value = false }
  }
  watch([options.projectId, options.permitted], reset, { flush: 'sync' })
  onUnmounted(() => { destroyed = true; reset() })
  return { items, preview, total, page, requestedPage, pageSize, loading, readState, sortBy, descending, load, reset }
}
