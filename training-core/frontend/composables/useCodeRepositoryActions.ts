import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useTrainingPermissions } from './useTrainingPermissions.ts'
import { useTrainingPluginNavigation } from './useTrainingPluginNavigation.ts'
import { repositoryName } from './repositoryPresentation.ts'
import type { CodeRepository } from './codeDeliveryParsers.ts'

export function useCodeRepositoryActions(options: {
  projectId: Readonly<{ value: string }>
  active: Readonly<{ value: boolean }>
  repositories: Readonly<{ value: CodeRepository[] }>
}) {
  const router = useRouter()
  const { showError } = useTrainingApi()
  const { t } = useTrainingI18n()
  const { hasPermission } = useTrainingPermissions()
  const { navigateToPluginPage } = useTrainingPluginNavigation(router)

  const canManage = computed(() => hasPermission('plugin.training-core.project.admin'))
  const canOpenEditor = computed(() => hasPermission('plugin.training-workspace.workspace.write'))

  const openingEditor = ref(false)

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
    try {
      const navigated = await navigateToPluginPage({
        pluginId: 'training-workspace',
        componentName: 'WorkspacePrivateEditorEntry',
        params: { projectId: project },
        query: repositoryId ? { repository_id: repositoryId } : {},
      }, () => !destroyed && request === navigationSerial && options.active.value)
      if (!navigated && request === navigationSerial) {
        showError(t('training_core.codeWorkspace.errors.editorUnavailable'))
      }
    } catch {
      if (request === navigationSerial) showError(t('training_core.codeWorkspace.errors.editorUnavailable'))
    } finally {
      if (request === navigationSerial) openingEditor.value = false
    }
  }

  function repositoryLabel(item: CodeRepository): string {
    return repositoryName(item.url)
  }

  watch(() => options.projectId.value, () => {
    navigationSerial += 1
    openingEditor.value = false
  }, { immediate: true, flush: 'sync' })

  onBeforeUnmount(() => {
    destroyed = true
    navigationSerial += 1
  })

  return {
    canManage,
    canOpenEditor,
    openingEditor,
    repository,
    openEditor,
    repositoryLabel,
  }
}
