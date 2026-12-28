import { computed, inject, markRaw, onBeforeUnmount, ref, shallowRef, watch, type Component } from 'vue'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useTrainingPermissions } from './useTrainingPermissions.ts'
import { resolvePluginPageRoute } from './pluginPageRoute.ts'
import { repositoryName } from './repositoryPresentation.ts'
import { renderEditorOpeningPage } from './editorOpeningPage.ts'
import type { CodeRepository } from './codeDeliveryParsers.ts'

export function useCodeRepositoryActions(options: {
  projectId: Readonly<{ value: string }>
  active: Readonly<{ value: boolean }>
  repositories: Readonly<{ value: CodeRepository[] }>
}) {
  const { showError } = useTrainingApi()
  const { t } = useTrainingI18n()
  const { hasPermission } = useTrainingPermissions()
  const host = inject<{
    listComponents?: (type: string) => Promise<unknown>
    loadComponent?: (pluginId: string, entry: string, meta: Record<string, unknown>) => Promise<Component>
  } | null>('pluginFrontendHost', null)

  const canManage = computed(() => hasPermission('plugin.training-core.project.admin'))
  const hasWorkspacePermission = computed(() => hasPermission('plugin.training-workspace.workspace.write'))
  const catalogEntry = shallowRef<Record<string, unknown> | null>(null)
  const canOpenEditor = computed(() => hasWorkspacePermission.value && catalogEntry.value !== null)
  const hasInferencePermission = computed(() => hasPermission('plugin.training-workspace.workspace.inference.use'))
  const inferenceCatalogPath = shallowRef<string | null>(null)
  const canConfigureInference = computed(() => canOpenEditor.value && hasInferencePermission.value && inferenceCatalogPath.value !== null)
  const inferenceSourcePath = computed(() => canConfigureInference.value ? inferenceCatalogPath.value : null)
  const canEditFile = computed(() => hasPermission('plugin.training-core.code.file.write'))

  const openingEditor = ref(false)
  const editorComponent = shallowRef<Component | null>(null)
  const editorRepositoryId = ref<string | undefined>()

  const repository = computed(
    () => options.repositories.value.find(item => item.status === 'active') || null,
  )
  let reservedEditorTab: Window | null = null
  function releaseReservedEditorTab(): void {
    const tab = reservedEditorTab
    reservedEditorTab = null
    try { if (tab && !tab.closed && tab.location.href === 'about:blank' && tab.document.documentElement.dataset.tenonEditorReservation === 'true') tab.close() } catch { /* user navigated elsewhere */ }
  }
  function takeEditorTab(): Window | null {
    const tab = reservedEditorTab
    reservedEditorTab = null
    return tab
  }
  function reserveEditorTab(): Window | null {
    let tab: Window | null = null
    try {
      tab = window.open('about:blank', '_blank')
      if (!tab) return null
      tab.opener = null
      tab.document.documentElement.dataset.tenonEditorReservation = 'true'
      renderEditorOpeningPage(tab, t('training_core.codeWorkspace.state.openingEditor'), t('training_core.codeWorkspace.state.openingEditorHint'), document.documentElement.lang)
      try { window.focus() } catch { /* browser controls tab focus */ }
      return tab
    } catch { try { tab?.close() } catch { /* opening blocked */ }; return null }
  }
  let navigationSerial = 0
  let destroyed = false

  let catalogSerial = 0
  async function probeEditor(): Promise<void> {
    const request = ++catalogSerial
    catalogEntry.value = null
    inferenceCatalogPath.value = null
    if (!hasWorkspacePermission.value || !options.active.value || !host?.listComponents || !host.loadComponent) return
    try {
      const rows = await host.listComponents('page')
      if (destroyed || request !== catalogSerial || !Array.isArray(rows)) return
      const matches = rows.filter((raw): raw is Record<string, unknown> => {
        if (typeof raw !== 'object' || raw === null) return false
        const item = raw as Record<string, unknown>
        const entry = item.entry_file ?? item.entryFile
        return (item.plugin_id ?? item.pluginId) === 'training-workspace'
          && (item.component_name ?? item.componentName) === 'WorkspacePrivateEditorEntry'
          && typeof entry === 'string' && Boolean(entry)
      })
      if (matches.length === 1) catalogEntry.value = matches[0]
      if (!hasInferencePermission.value) return
      // The workspace plugin owns its AI page URL. Discover it from the same
      // authoritative catalog and fail closed when it is absent or ambiguous.
      const inferencePages = rows.filter((raw): raw is Record<string, unknown> => {
        if (typeof raw !== 'object' || raw === null) return false
        const item = raw as Record<string, unknown>
        return (item.plugin_id ?? item.pluginId) === 'training-workspace'
          && (item.component_name ?? item.componentName) === 'WorkspaceAiGovernance'
      })
      if (inferencePages.length === 1) {
        const route = inferencePages[0].route_path ?? inferencePages[0].routePath
        if (typeof route === 'string') inferenceCatalogPath.value = resolvePluginPageRoute(route, {})
      }
    } catch { /* catalog unavailable: the inline editor remains available */ }
  }

  async function openEditor(repositoryId?: string): Promise<void> {
    const project = options.projectId.value
    if (!project || !canOpenEditor.value || openingEditor.value || !options.active.value) return
    const request = ++navigationSerial
    openingEditor.value = true
    // Reserve the destination during the click, before the asynchronous component load.
    reservedEditorTab = reserveEditorTab()
    const current = () => !destroyed && request === navigationSerial && options.active.value && options.projectId.value === project && canOpenEditor.value
    let loadDeadline: ReturnType<typeof setTimeout> | undefined
    try {
      if (!host?.listComponents || !host.loadComponent) throw new Error('editor component loader unavailable')
      const resolveEditor = async () => {
        const meta = catalogEntry.value
        if (!meta) return null
        return host.loadComponent!('training-workspace', String(meta.entry_file ?? meta.entryFile), meta)
      }
      const component = await Promise.race([
        resolveEditor(),
        new Promise<null>(resolve => { loadDeadline = setTimeout(() => resolve(null), 15000) }),
      ])
      if (!current()) return
      if (!component) throw new Error('editor component unavailable')
      editorRepositoryId.value = repositoryId
      editorComponent.value = markRaw(component)
    } catch {
      if (current()) {
        showError(t('training_core.codeWorkspace.errors.editorUnavailable'))
        catalogEntry.value = null
      }
    } finally {
      if (loadDeadline !== undefined) clearTimeout(loadDeadline)
      if (request === navigationSerial && !editorComponent.value) {
        releaseReservedEditorTab()
        openingEditor.value = false
      }
    }
  }

  function closeEditor(): void {
    navigationSerial++
    releaseReservedEditorTab()
    editorComponent.value = null
    editorRepositoryId.value = undefined
    openingEditor.value = false
  }

  function repositoryLabel(item: CodeRepository): string {
    return repositoryName(item.url)
  }

  watch(() => [options.projectId.value, options.active.value, hasWorkspacePermission.value, hasInferencePermission.value, repository.value?.id] as const, () => {
    closeEditor()
    void probeEditor()
  }, { immediate: true, flush: 'sync' })

  onBeforeUnmount(() => {
    destroyed = true
    closeEditor()
  })

  return {
    canManage,
    canOpenEditor,
    canConfigureInference,
    inferenceSourcePath,
    canEditFile,
    openingEditor,
    editorComponent,
    editorRepositoryId,
    takeEditorTab,
    closeEditor,
    repository,
    openEditor,
    repositoryLabel,
  }
}
