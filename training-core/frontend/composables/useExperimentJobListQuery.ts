import { computed, ref, watch, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { TrainingJobListItem } from '../types/experimentDetail.ts'
import { canonicalUuid } from '../utils/uuid.ts'

export interface ExperimentJobListQuery { search: string; page: number; pageSize: number; sortBy: string; descending: boolean }
const sorts = ['entrypoint', 'state', 'submitted_by_user_id', 'estimated_gpu_hours', 'submitted_at']
const sizes = [10, 25, 50, 100, -1]

export function parseExperimentJobListQuery(query: Record<string, unknown>): ExperimentJobListQuery {
  const page = typeof query.page === 'string' && /^[1-9]\d{0,8}$/.test(query.page) ? Number(query.page) : 1
  const pageSize = sizes.find(size => String(size) === query.pageSize) ?? 10
  const sortBy = typeof query.sortBy === 'string' && sorts.includes(query.sortBy) ? query.sortBy : ''
  return { search: typeof query.q === 'string' ? query.q.trim() : '', page, pageSize, sortBy, descending: Boolean(sortBy && query.sortDesc === 'true') }
}

export async function readExperimentSubmitterEmailMatches(
  fetchPage: (page: number, signal: AbortSignal) => Promise<unknown>, signal: AbortSignal,
): Promise<ReadonlySet<string>> {
  const matched = new Set<string>()
  let pages = 1
  for (let page = 1; page <= pages; page++) {
    const value = await fetchPage(page, signal)
    if (signal.aborted) return new Set()
    if (!value || typeof value !== 'object') throw new Error('Invalid contact search response')
    const row = value as Record<string, unknown>
    if (typeof row.maxPage !== 'number' || !Number.isInteger(row.maxPage) || row.maxPage < 0 || row.maxPage > 50
      || row.currentPage !== page || !Array.isArray(row.matched_job_ids) || row.matched_job_ids.length > 200
      || (row.maxPage === 0 && row.matched_job_ids.length !== 0)) throw new Error('Invalid contact search pagination')
    if (page === 1) pages = row.maxPage
    else if (pages !== row.maxPage) throw new Error('Contact search pagination changed')
    for (const id of row.matched_job_ids) {
      if (typeof id !== 'string' || !/^[0-9a-fA-F]{32}$/.test(canonicalUuid(id))) throw new Error('Invalid contact search job')
      const key = canonicalUuid(id)
      if (matched.has(key)) throw new Error('Duplicate contact search job')
      matched.add(key)
    }
  }
  return matched
}

export function useExperimentJobListQuery(options: {
  jobs: Readonly<Ref<TrainingJobListItem[]>>; searchText: (job: TrainingJobListItem) => string
  active: Readonly<Ref<boolean>>; ready: Readonly<Ref<boolean>>
  contactSearch?: (search: string, signal: AbortSignal) => Promise<ReadonlySet<string>>
}) {
  const route = useRoute(), router = useRouter()
  const state = computed(() => parseExperimentJobListQuery(route.query))
  const privateSearch = ref<string | null>(null)
  const effectiveSearch = computed(() => privateSearch.value ?? state.value.search)
  // SSE can replace whole job DTOs without changing ready or the current query.
  // Watch identity only: state, metrics, order and referential changes do not require another audited lookup.
  const contactJobIdentity = computed(() => JSON.stringify([...new Set(options.jobs.value.map(job =>
    JSON.stringify([canonicalUuid(job.id), String(job.submitted_by_user_id ?? ''), String(job.submitted_by?.id ?? '')]),
  ))].sort()))
  const contactMatches = ref<ReadonlySet<string>>(new Set())
  const contactSearchPending = ref(false), contactSearchError = ref(false)
  const localMatch = (job: TrainingJobListItem, query: string) => options.searchText(job).toLowerCase().includes(query) || job.id.toLowerCase().includes(query)
  const filteredJobs = computed(() => {
    const query = effectiveSearch.value.toLowerCase()
    return query ? options.jobs.value.filter(job => localMatch(job, query) || contactMatches.value.has(canonicalUuid(job.id))) : options.jobs.value
  })
  const page = computed(() => Math.min(state.value.page, state.value.pageSize === -1 ? 1 : Math.max(1, Math.ceil(filteredJobs.value.length / state.value.pageSize))))
  function write(next: ExperimentJobListQuery, replace: boolean): void {
    if (!options.active.value || !options.ready.value) return
    const query = { ...route.query }
    for (const key of ['q', 'page', 'pageSize', 'sortBy', 'sortDesc']) delete query[key]
    if (next.search && !next.search.includes('@')) query.q = next.search
    if (next.page !== 1) query.page = String(next.page)
    if (next.pageSize !== 10) query.pageSize = String(next.pageSize)
    if (next.sortBy) { query.sortBy = next.sortBy; query.sortDesc = String(next.descending) }
    const target = { query, hash: route.hash }
    if (router.resolve(target).fullPath === route.fullPath) return
    if (replace) void router.replace(target)
    else void router.push(target)
  }
  const search = computed({ get: () => effectiveSearch.value, set: (value: string | null) => {
    if (!options.active.value || !options.ready.value) return
    const next = value?.trim() || ''
    privateSearch.value = next.includes('@') ? next : null
    write({ ...state.value, search: privateSearch.value === null ? next : '', page: 1 }, true)
  } })
  watch(() => route.path, () => { privateSearch.value = null })
  watch([() => state.value.search, options.active, options.ready], ([value, active, ready]) => {
    if (value.includes('@')) {
      privateSearch.value = value
      if (active && ready) write({ ...state.value, search: '' }, true)
    } else if (value) privateSearch.value = null
  }, { immediate: true })
  watch([effectiveSearch, options.active, options.ready, () => route.path, contactJobIdentity], ([value, active, ready], _old, onCleanup) => {
    contactMatches.value = new Set(); contactSearchPending.value = false; contactSearchError.value = false
    const query = value.trim()
    const lookup = options.contactSearch
    if (!lookup || !active || !ready || !query || query.length > 254 || options.jobs.value.every(job => localMatch(job, query.toLowerCase()))) return
    const controller = new AbortController()
    let current = true
    contactSearchPending.value = true
    const timer = setTimeout(async () => {
      try {
        const matches = await lookup(query, controller.signal)
        if (current) contactMatches.value = matches
      } catch { if (current) contactSearchError.value = true }
      finally { if (current) contactSearchPending.value = false }
    }, 300)
    onCleanup(() => { current = false; clearTimeout(timer); controller.abort() })
  }, { immediate: true })
  function change(value: { page: number; pageSize: number; sortBy: string; descending: boolean }): void {
    const changed = value.pageSize !== state.value.pageSize || value.sortBy !== state.value.sortBy || value.descending !== state.value.descending
    write({ ...state.value, ...value, page: changed ? 1 : value.page }, false)
  }
  watch([page, () => state.value.page, options.active, options.ready, contactSearchPending], () => {
    if (!contactSearchPending.value && page.value !== state.value.page) write({ ...state.value, page: page.value }, true)
  }, { immediate: true })
  return { search, filteredJobs, contactSearchPending, contactSearchError, page, pageSize: computed(() => state.value.pageSize), sortBy: computed(() => state.value.sortBy), descending: computed(() => state.value.descending), change }
}
