import { computed, inject, markRaw, onBeforeUnmount, ref, shallowRef, watch, type Component } from 'vue'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useTrainingPermissions } from './useTrainingPermissions.ts'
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
  const canEditFile = computed(() => hasPermission('plugin.training-core.code.file.write'))

  const openingEditor = ref(false)
  const editorComponent = shallowRef<Component | null>(null)
  const editorRepositoryId = ref<string | undefined>()
  const editorNavigationWindow = shallowRef<Window | null>(null)

  const repository = computed(
    () => options.repositories.value.find(item => item.status === 'active') || null,
  )
  function closeReservedTab(): void {
    const tab = editorNavigationWindow.value
    try { if (tab && !tab.closed && tab.location.href === 'about:blank') tab.close() } catch { /* the tab was navigated elsewhere */ }
    editorNavigationWindow.value = null
  }
  let navigationSerial = 0
  let destroyed = false

  let catalogSerial = 0
  async function probeEditor(): Promise<void> {
    const request = ++catalogSerial
    catalogEntry.value = null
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
    } catch { /* catalog unavailable: the inline editor remains available */ }
  }

  async function openEditor(repositoryId?: string): Promise<void> {
    const project = options.projectId.value
    if (!project || !canOpenEditor.value || openingEditor.value || !options.active.value) return
    const request = ++navigationSerial
    openingEditor.value = true
    let tab: Window | null = null
    try {
      tab = window.open('about:blank', '_blank')
      if (tab) {
        tab.opener = null
        renderEditorOpeningPage(tab, t('training_core.codeWorkspace.state.openingEditor'), t('training_core.codeWorkspace.state.openingEditorHint'), document.documentElement.lang)
      }
      editorNavigationWindow.value = tab
    } catch { tab?.close(); editorNavigationWindow.value = null }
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
        closeReservedTab()
        openingEditor.value = false
      }
    }
  }

  function closeEditor(): void {
    navigationSerial++
    if (!editorComponent.value) closeReservedTab()
    editorComponent.value = null
    editorNavigationWindow.value = null
    editorRepositoryId.value = undefined
    openingEditor.value = false
  }

  function repositoryLabel(item: CodeRepository): string {
    return repositoryName(item.url)
  }

  watch(() => [options.projectId.value, options.active.value, hasWorkspacePermission.value, repository.value?.id] as const, () => {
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
    canEditFile,
    openingEditor,
    editorComponent,
    editorRepositoryId,
    editorNavigationWindow,
    closeEditor,
    repository,
    openEditor,
    repositoryLabel,
  }
}
