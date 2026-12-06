import { computed, inject, onUnmounted, reactive, watch } from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'
import type { WorkspaceDetailPanel } from './useWorkspaceSessionDetails.ts'
import { workspaceUuid } from './workspaceUuid.ts'

export const WORKSPACE_SESSION_STATES = [
  'pending', 'provisioning', 'stopped', 'queued', 'starting', 'running',
  'idle', 'stopping', 'dormant', 'failed', 'expired', 'error', 'deleting',
] as const

export interface WorkspaceManagerNavigation {
  project: string
  owner: string
  state: string
  activity: 'all' | '7d' | '30d'
  search: string
  page: number
  pageSize: number
  workspace: string
  panel: WorkspaceDetailPanel | ''
}

function scalar(value: unknown): string { return typeof value === 'string' ? value : '' }

export function parseWorkspaceManagerQuery(query: Record<string, unknown>): WorkspaceManagerNavigation {
  const panel = scalar(query.panel)
  const workspace = workspaceUuid(scalar(query.workspace))
  const owner = scalar(query.ownerId)
  const state = scalar(query.state)
  const activity = scalar(query.activity)
  const page = scalar(query.page)
  const pageSize = Number(scalar(query.pageSize))
  return {
    project: workspaceUuid(scalar(query.projectId)) || 'all',
    owner: /^[1-9]\d{0,14}$/.test(owner) ? owner : 'all',
    state: WORKSPACE_SESSION_STATES.some(value => value === state) ? state : 'all',
    activity: activity === '7d' || activity === '30d' ? activity : 'all',
    search: scalar(query.q).length <= 200 ? scalar(query.q).trim() : '',
    page: /^[1-9]\d{0,5}$/.test(page) ? Number(page) : 1,
    pageSize: [10, 15, 20].includes(pageSize) ? pageSize : 0,
    workspace: workspace && ['runtime', 'operations', 'traffic', 'diagnostics'].includes(panel) ? workspace : '',
    panel: workspace && (panel === 'runtime' || panel === 'operations' || panel === 'traffic' || panel === 'diagnostics') ? panel : '',
  }
}

export function workspaceManagerQuery(state: WorkspaceManagerNavigation): Record<string, string> {
  const query: Record<string, string> = {}
  if (state.project !== 'all') query.projectId = state.project
  if (state.owner !== 'all') query.ownerId = state.owner
  if (state.state !== 'all') query.state = state.state
  if (state.activity !== 'all') query.activity = state.activity
  if (state.search) query.q = state.search
  if (state.page > 1) query.page = String(state.page)
  if (state.pageSize) query.pageSize = String(state.pageSize)
  if (state.workspace && state.panel) { query.workspace = state.workspace; query.panel = state.panel }
  return query
}

export function useWorkspaceManagerNavigation() {
  const route = inject(routeLocationKey, null)
  const router = inject(routerKey, null)
  const state = reactive(parseWorkspaceManagerQuery(route?.query || {}))
  let repairing = false
  let requested = ''
  let disposed = false
  let searchTimer: ReturnType<typeof setTimeout> | null = null
  let stopConsumed: string | null = null
  const fingerprint = computed(() => JSON.stringify(workspaceManagerQuery(state)))

  watch(() => route?.query, query => {
    if (!query) return
    if (searchTimer) clearTimeout(searchTimer)
    searchTimer = null
    requested = ''
    if (query.action !== 'stop') stopConsumed = null
    Object.assign(state, parseWorkspaceManagerQuery(query))
  })

  watch(fingerprint, value => {
    const replace = repairing
    repairing = false
    if (searchTimer) clearTimeout(searchTimer)
    searchTimer = null
    if (!route || !router || disposed || value === requested) return
    const current = parseWorkspaceManagerQuery(route.query)
    if (value === JSON.stringify(workspaceManagerQuery(current))) return
    const searchOnly = state.search !== current.search && state.project === current.project
      && state.owner === current.owner && state.state === current.state && state.activity === current.activity
      && (state.page === current.page || state.page === 1) && state.pageSize === current.pageSize
      && state.workspace === current.workspace && state.panel === current.panel
    const commit = () => {
      searchTimer = null
      if (disposed) return
      requested = value
      const navigation = { path: route.path, query: workspaceManagerQuery(state) }
      void (replace || searchOnly ? router.replace(navigation) : router.push(navigation)).catch(() => { requested = '' })
    }
    if (searchOnly) searchTimer = setTimeout(commit, 350)
    else commit()
  }, { flush: 'post' })

  function open(panel: WorkspaceDetailPanel, workspaceId: string) {
    state.workspace = workspaceUuid(workspaceId)
    state.panel = state.workspace ? panel : ''
  }

  function close() { state.workspace = ''; state.panel = '' }

  function reconcile(projectIds: string[], ownerIds: string[], total: number, pageSize: number) {
    const before = fingerprint.value
    if (state.project !== 'all' && !projectIds.some(value => workspaceUuid(value) === state.project)) state.project = 'all'
    if (state.owner !== 'all' && !ownerIds.includes(state.owner)) state.owner = 'all'
    state.page = Math.min(state.page, Math.max(1, Math.ceil(total / pageSize)))
    if (before !== fingerprint.value) repairing = true
  }

  function consumeStopTarget(): string | null {
    const params = new URLSearchParams(window.location.search)
    const query = route?.query || {
      action: params.getAll('action').length === 1 ? params.get('action') : '',
      workspace: params.getAll('workspace').length === 1 ? params.get('workspace') : '',
    }
    if (query.action !== 'stop') return null
    const target = workspaceUuid(query.workspace)
    const key = scalar(query.workspace)
    if (stopConsumed === key) return null
    stopConsumed = key
    if (router && route) {
      void router.replace({ path: route.path, query: workspaceManagerQuery(state) }).catch(() => undefined)
    } else {
      window.history.replaceState(window.history.state, '', window.location.pathname)
    }
    return target
  }

  onUnmounted(() => { disposed = true; if (searchTimer) clearTimeout(searchTimer) })
  return { state, open, close, reconcile, consumeStopTarget }
}
