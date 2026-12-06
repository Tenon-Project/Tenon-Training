import { computed, inject, onUnmounted, reactive, watch } from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'

export const CVAT_IMPORT_STATUSES = ['queued', 'exporting', 'waiting_cvat', 'importing', 'validating', 'completed', 'failed', 'cancelled'] as const
const sortKeys = ['dataset_name', 'source_name_snapshot', 'template_id', 'status', 'progress', 'created_at']
export interface CvatImportNavigation {
  search: string
  status: string
  page: number
  pageSize: number
  run: string
  sort: string
  order: 'asc' | 'desc'
}
export interface CvatImportSort { key: string; order?: boolean | 'asc' | 'desc' }

export function cvatRunId(value: unknown): string {
  if (typeof value !== 'string' || !/^(?:[a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$/i.test(value)) return ''
  return value.replaceAll('-', '').toLowerCase()
}

function scalar(value: unknown): string { return typeof value === 'string' ? value : '' }
export function parseCvatImportQuery(query: Record<string, unknown>): CvatImportNavigation {
  const page = scalar(query.page)
  const size = Number(scalar(query.pageSize))
  const status = scalar(query.status)
  const sort = scalar(query.sort)
  return { search: scalar(query.q).length <= 200 ? scalar(query.q).trim() : '',
    status: CVAT_IMPORT_STATUSES.some(item => item === status) ? status : '',
    page: /^[1-9]\d{0,5}$/.test(page) ? Number(page) : 1,
    pageSize: [10, 25, 50, 100, -1].includes(size) ? size : 10,
    run: cvatRunId(query.run), sort: sortKeys.includes(sort) ? sort : '',
    order: query.order === 'desc' ? 'desc' : 'asc' }
}
export function cvatImportQuery(state: CvatImportNavigation): Record<string, string> {
  const query: Record<string, string> = {}
  if (state.search.trim()) query.q = state.search.trim().slice(0, 200)
  if (state.status) query.status = state.status
  if (state.page > 1) query.page = String(state.page)
  if (state.pageSize !== 10) query.pageSize = String(state.pageSize)
  if (state.run) query.run = state.run
  if (state.sort) { query.sort = state.sort; query.order = state.order }
  return query
}

export function useCvatImportNavigation() {
  const route = inject(routeLocationKey, null)
  const router = inject(routerKey, null)
  const state = reactive(parseCvatImportQuery(route?.query || {}))
  const fingerprint = computed(() => JSON.stringify(cvatImportQuery(state)))
  const sortBy = computed<CvatImportSort[]>(() => state.sort ? [{ key: state.sort, order: state.order }] : [])
  let requested = ''
  let repair = false
  let destroyed = false
  let timer: ReturnType<typeof setTimeout> | null = null
  function clearTimer(): void { if (timer) clearTimeout(timer); timer = null }
  watch(() => route?.query, query => {
    clearTimer()
    requested = ''
    if (query) Object.assign(state, parseCvatImportQuery(query))
  })
  watch(fingerprint, value => {
    const replace = repair
    repair = false
    clearTimer()
    if (!route || !router || destroyed || value === requested) return
    const current = parseCvatImportQuery(route.query)
    if (value === JSON.stringify(cvatImportQuery(current))) return
    const searchOnly = state.search !== current.search && state.status === current.status
      && state.pageSize === current.pageSize && state.run === current.run && state.sort === current.sort && state.order === current.order
    const commit = () => {
      timer = null
      if (destroyed) return
      requested = value
      void (replace || searchOnly ? router.replace : router.push)({ path: route.path, query: cvatImportQuery(state) })
        .catch(() => { requested = '' })
    }
    if (searchOnly) timer = setTimeout(commit, 350)
    else commit()
  }, { flush: 'post' })

  function setSearch(value: string | null): void { state.search = value || ''; state.page = 1 }
  function setStatus(value: string): void { state.status = CVAT_IMPORT_STATUSES.some(item => item === value) ? value : ''; state.page = 1 }
  function setPageSize(value: number): void { if ([10, 25, 50, 100, -1].includes(value)) state.pageSize = value; state.page = 1 }
  function setSort(value: CvatImportSort[]): void {
    const first = value[0]
    state.sort = first && sortKeys.includes(first.key) ? first.key : ''
    state.order = first?.order === 'desc' ? 'desc' : 'asc'
    state.page = 1
  }
  function reconcile(total: number, runIds: string[]): void {
    const before = fingerprint.value
    state.page = Math.min(state.page, Math.max(1, state.pageSize === -1 ? 1 : Math.ceil(total / state.pageSize)))
    if (state.run && !runIds.some(id => cvatRunId(id) === state.run)) state.run = ''
    if (before !== fingerprint.value) repair = true
  }
  function open(id: string): void { state.run = cvatRunId(id) }
  function close(): void { state.run = '' }
  onUnmounted(() => { destroyed = true; clearTimer() })
  return { state, sortBy, setSearch, setStatus, setPageSize, setSort, reconcile, open, close }
}
