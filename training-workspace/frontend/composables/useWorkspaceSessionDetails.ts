import { onUnmounted, ref } from 'vue'
import type { SessionRow, WorkspaceOperation, WorkspaceTrafficSummary } from '../types/workspaceSession.ts'
import type { WorkspaceDiagnostics } from '../types/workspaceDiagnostics.ts'
import { useWorkspaceApi } from './useWorkspaceApi.ts'
import { useWorkspaceI18n } from './useWorkspaceI18n.ts'
import { workspaceEndpoints } from './workspaceEndpoints.ts'
import { parseWorkspaceDiagnostics, parseWorkspaceOperations, parseWorkspaceTraffic } from './workspaceSessionDetailParsers.ts'
import { sameWorkspaceUuid } from './workspaceUuid.ts'

export type WorkspaceDetailPanel = 'runtime' | 'operations' | 'traffic' | 'diagnostics'

export function useWorkspaceSessionDetails() {
  const { apiCall } = useWorkspaceApi()
  const { t } = useWorkspaceI18n()
  const selected = ref<{ panel: WorkspaceDetailPanel; workspace: SessionRow } | null>(null)
  const loading = ref(false)
  const error = ref('')
  const operations = ref<WorkspaceOperation[]>([])
  const traffic = ref<WorkspaceTrafficSummary | null>(null)
  const diagnostics = ref<WorkspaceDiagnostics | null>(null)
  let serial = 0
  let disposed = false
  let controller: AbortController | null = null
  let pending: Promise<void> | null = null

  function close() {
    serial += 1
    controller?.abort()
    controller = null
    pending = null
    selected.value = null
    loading.value = false
    error.value = ''
    operations.value = []
    traffic.value = null
    diagnostics.value = null
  }

  function open(panel: WorkspaceDetailPanel, workspace: SessionRow): Promise<void> {
    if (loading.value && pending && selected.value?.panel === panel
      && sameWorkspaceUuid(selected.value.workspace.id, workspace.id) && sameWorkspaceUuid(selected.value.workspace.project_id, workspace.project_id)) return pending
    close()
    if (disposed) return Promise.resolve()
    selected.value = { panel, workspace }
    if (panel === 'runtime') return Promise.resolve()
    const request = ++serial
    controller = new AbortController()
    const signal = controller.signal
    loading.value = true
    pending = load(panel, workspace, request, signal)
    return pending
  }

  async function load(panel: Exclude<WorkspaceDetailPanel, 'runtime'>, workspace: SessionRow, request: number, signal: AbortSignal) {
    try {
      if (panel === 'operations') {
        const value = await apiCall<unknown>(client => client.get(workspaceEndpoints.operations(workspace.project_id, workspace.id), { params: { limit: 20 }, signal }), true)
        const parsed = parseWorkspaceOperations(value, workspace.id)
        if (!disposed && request === serial) operations.value = parsed
      } else if (panel === 'traffic') {
        const value = await apiCall<unknown>(client => client.get(workspaceEndpoints.traffic(workspace.project_id, workspace.id), { signal }), true)
        const parsed = parseWorkspaceTraffic(value, workspace.id)
        if (!disposed && request === serial) traffic.value = parsed
      } else {
        const value = await apiCall<unknown>(client => client.get(workspaceEndpoints.diagnostics(workspace.project_id, workspace.id), { signal }), true)
        const parsed = parseWorkspaceDiagnostics(value, workspace.project_id, workspace.id)
        if (!disposed && request === serial) diagnostics.value = parsed
      }
    } catch {
      if (!disposed && request === serial) {
        error.value = panel === 'operations'
          ? t('training_workspace.manager.operationsLoadError', '无法加载操作记录，请重试。')
          : panel === 'traffic'
            ? t('training_workspace.manager.traffic.loadError', '无法加载流量用量，请重试。')
            : t('training_workspace.diagnostics.loadError', '无法加载诊断信息，请重试')
      }
    } finally {
      if (!disposed && request === serial) {
        loading.value = false
        controller = null
        pending = null
      }
    }
  }

  function refresh() {
    const current = selected.value
    return current ? open(current.panel, current.workspace) : Promise.resolve()
  }

  onUnmounted(() => { disposed = true; close() })
  return { selected, loading, error, operations, traffic, diagnostics, open, close, refresh }
}
