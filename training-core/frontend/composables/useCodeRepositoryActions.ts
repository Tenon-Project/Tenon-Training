import { computed, inject, markRaw, onBeforeUnmount, ref, shallowRef, watch, type Component } from 'vue'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useTrainingPermissions } from './useTrainingPermissions.ts'
import { repositoryName } from './repositoryPresentation.ts'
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
  const canOpenEditor = computed(() => hasPermission('plugin.training-workspace.workspace.write'))

  const openingEditor = ref(false)
  const editorComponent = shallowRef<Component | null>(null)
  const editorRepositoryId = ref<string | undefined>()

  const repository = computed(
    () => options.repositories.value.find(item => item.status === 'active') || null,
  )
  let navigationSerial = 0
  let destroyed = false

  async function openEditor(repositoryId?: string): Promise<void> {
    const project = options.projectId.value
    if (!project || !canOpenEditor.value || openingEditor.value || !options.active.value) return
    const request = ++navigationSerial
    openingEditor.value = true
    const current = () => !destroyed && request === navigationSerial && options.active.value && options.projectId.value === project && canOpenEditor.value
    let loadDeadline: ReturnType<typeof setTimeout> | undefined
    try {
      if (!host?.listComponents || !host.loadComponent) throw new Error('editor component loader unavailable')
      const resolveEditor = async () => {
        const rows = await host.listComponents!('page')
        if (!current() || !Array.isArray(rows)) return null
        const matches = rows.filter((raw): raw is Record<string, unknown> => {
          if (typeof raw !== 'object' || raw === null) return false
          const item = raw as Record<string, unknown>
          return (item.plugin_id ?? item.pluginId) === 'training-workspace' &&
            (item.component_name ?? item.componentName) === 'WorkspacePrivateEditorEntry'
        })
        if (matches.length !== 1) return null
        const meta = matches[0]
        const entry = meta.entry_file ?? meta.entryFile
        if (typeof entry !== 'string' || !entry) return null
        return host.loadComponent!('training-workspace', entry, meta)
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
      if (current()) showError(t('training_core.codeWorkspace.errors.editorUnavailable'))
    } finally {
      if (loadDeadline !== undefined) clearTimeout(loadDeadline)
      if (request === navigationSerial && !editorComponent.value) openingEditor.value = false
    }
  }

  function closeEditor(): void {
    navigationSerial++
    editorComponent.value = null
    editorRepositoryId.value = undefined
    openingEditor.value = false
  }

  function repositoryLabel(item: CodeRepository): string {
    return repositoryName(item.url)
  }

  watch(() => [options.projectId.value, options.active.value, canOpenEditor.value, repository.value?.id] as const, closeEditor, { immediate: true, flush: 'sync' })

  onBeforeUnmount(() => {
    destroyed = true
    closeEditor()
  })

  return {
    canManage,
    canOpenEditor,
    openingEditor,
    editorComponent,
    editorRepositoryId,
    closeEditor,
    repository,
    openEditor,
    repositoryLabel,
  }
}
