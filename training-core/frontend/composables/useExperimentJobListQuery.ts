import { computed, watch, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { TrainingJobListItem } from '../types/experimentDetail.ts'

export interface ExperimentJobListQuery { search: string; page: number; pageSize: number; sortBy: string; descending: boolean }
const sorts = ['entrypoint', 'state', 'submitted_by_user_id', 'estimated_gpu_hours', 'submitted_at']
const sizes = [10, 25, 50, 100, -1]

export function parseExperimentJobListQuery(query: Record<string, unknown>): ExperimentJobListQuery {
  const page = typeof query.page === 'string' && /^[1-9]\d{0,8}$/.test(query.page) ? Number(query.page) : 1
  const pageSize = sizes.find(size => String(size) === query.pageSize) ?? 10
  const sortBy = typeof query.sortBy === 'string' && sorts.includes(query.sortBy) ? query.sortBy : ''
  return { search: typeof query.q === 'string' ? query.q.trim() : '', page, pageSize, sortBy, descending: Boolean(sortBy && query.sortDesc === 'true') }
}

export function useExperimentJobListQuery(options: {
  jobs: Readonly<Ref<TrainingJobListItem[]>>; searchText: (job: TrainingJobListItem) => string
  active: Readonly<Ref<boolean>>; ready: Readonly<Ref<boolean>>
}) {
  const route = useRoute(), router = useRouter()
  const state = computed(() => parseExperimentJobListQuery(route.query))
  const filteredJobs = computed(() => {
    const query = state.value.search.toLowerCase()
    return query ? options.jobs.value.filter(job => options.searchText(job).toLowerCase().includes(query) || job.id.toLowerCase().includes(query)) : options.jobs.value
  })
  const page = computed(() => Math.min(state.value.page, state.value.pageSize === -1 ? 1 : Math.max(1, Math.ceil(filteredJobs.value.length / state.value.pageSize))))
  function write(next: ExperimentJobListQuery, replace: boolean): void {
    if (!options.active.value || !options.ready.value) return
    const query = { ...route.query }
    for (const key of ['q', 'page', 'pageSize', 'sortBy', 'sortDesc']) delete query[key]
    if (next.search) query.q = next.search
    if (next.page !== 1) query.page = String(next.page)
    if (next.pageSize !== 10) query.pageSize = String(next.pageSize)
    if (next.sortBy) { query.sortBy = next.sortBy; query.sortDesc = String(next.descending) }
    const target = { query, hash: route.hash }
    if (router.resolve(target).fullPath === route.fullPath) return
    if (replace) void router.replace(target)
    else void router.push(target)
  }
  const search = computed({ get: () => state.value.search, set: (value: string | null) => write({ ...state.value, search: value?.trim() || '', page: 1 }, true) })
  function change(value: { page: number; pageSize: number; sortBy: string; descending: boolean }): void {
    const changed = value.pageSize !== state.value.pageSize || value.sortBy !== state.value.sortBy || value.descending !== state.value.descending
    write({ ...state.value, ...value, page: changed ? 1 : value.page }, false)
  }
  watch([page, () => state.value.page, options.active, options.ready], () => {
    if (page.value !== state.value.page) write({ ...state.value, page: page.value }, true)
  }, { immediate: true })
  return { search, filteredJobs, page, pageSize: computed(() => state.value.pageSize), sortBy: computed(() => state.value.sortBy), descending: computed(() => state.value.descending), change }
}
