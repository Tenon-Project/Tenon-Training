import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import { useTrainingPermissions } from './useTrainingPermissions.ts'
import { useTrainingPluginNavigation } from './useTrainingPluginNavigation.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { repositoryName } from './repositoryPresentation.ts'
import type { CodeRepository } from './codeDeliveryParsers.ts'

/**
 * 项目代码仓库的动作：进入在线编辑器、发布代码镜像。
 *
 * 仓库由系统在项目创建时自动开通，用户不能手动新建，因此这里没有建仓动作；
 * 开通失败的诊断与重试入口在创建记录对话框里。
 *
 * 平台不向用户暴露底层代码托管服务的界面或域名：浏览、分支切换与克隆地址
 * 都在本插件页面内完成，克隆凭据由平台另行签发。
 *
 * 所有权限判断集中在这里，页面组件只读计算属性。
 */
export function useCodeRepositoryActions(options: {
  projectId: Readonly<{ value: string }>
  active: Readonly<{ value: boolean }>
  repositories: Readonly<{ value: CodeRepository[] }>
  onChanged: () => void | Promise<void>
}) {
  const router = useRouter()
  const { apiCall, showError, showSuccess } = useTrainingApi()
  const { t } = useTrainingI18n()
  const { hasPermission } = useTrainingPermissions()
  const { navigateToPluginPage } = useTrainingPluginNavigation(router)

  const canManage = computed(() => hasPermission('plugin.training-core.project.admin'))
  const canSubmitJob = computed(() => hasPermission('plugin.training-core.job.submit'))
  const canOpenEditor = computed(() => hasPermission('plugin.training-workspace.workspace.write'))

  const openingEditor = ref(false)
  const publishingCommit = ref('')
  const publishError = ref('')

  const repository = computed(
    () => options.repositories.value.find(item => item.status === 'active') || null,
  )
  let navigationSerial = 0
  let destroyed = false

  async function publishCommit(repositoryId: string, commit: string): Promise<boolean> {
    const project = options.projectId.value
    if (!project || !repositoryId || !commit || publishingCommit.value) return false
    publishingCommit.value = commit
    publishError.value = ''
    try {
      await apiCall<unknown>(
        client => client.post(
          trainingEndpoints.code.createSnapshot(repositoryId),
          { ref: commit },
        ),
        { silent: true },
      )
      showSuccess(t('training_core.codeWorkspace.actions.versionQueued'))
      await options.onChanged()
      return true
    } catch {
      publishError.value = t('training_core.codeWorkspace.errors.versionCreateFailed')
      return false
    } finally {
      if (!destroyed) publishingCommit.value = ''
    }
  }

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
    canSubmitJob,
    canOpenEditor,
    openingEditor,
    publishingCommit,
    publishError,
    repository,
    openEditor,
    publishCommit,
    repositoryLabel,
  }
}
