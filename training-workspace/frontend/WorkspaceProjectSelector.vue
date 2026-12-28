<template>
  <v-container class="workspace-project-selector" fluid>
    <div class="workspace-project-selector__header">
      <div>
        <h1 class="text-h5">{{ t('training_workspace.projectSelector.title', '编辑代码') }}</h1>
      </div>
      <v-btn icon="mdi-refresh" variant="text" :loading="busy" :aria-label="t('training_workspace.projectSelector.refreshAria', '刷新项目')" @click="loadProjects" />
    </div>

    <v-alert v-if="loadError" type="error" variant="tonal" class="mb-4">{{ loadError }}</v-alert>
    <v-progress-linear v-if="busy && !projects.length" indeterminate color="primary" class="mb-4" />
    <v-alert v-else-if="!projects.length" type="info" variant="tonal">{{ t('training_workspace.projectSelector.empty', '当前账户没有可用的训练项目。') }}</v-alert>
    <v-list v-else border density="comfortable">
      <v-list-item
        v-for="project in projects"
        :key="project.id"
        :title="project.name"
        append-icon="mdi-chevron-right"
        @click="openProject(project)"
      />
    </v-list>
    <WorkspacePrivateEditorEntry v-if="selectedProject" :project-id="selectedProject.id" embedded :take-editor-tab="takeEditorTab" @close="closeProject" />
  </v-container>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import WorkspacePrivateEditorEntry from './WorkspacePrivateEditorEntry.vue'
import { useWorkspaceApi, workspaceErrorMessage } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { closeEditorPreparationTab, reserveEditorPreparationTab } from './composables/editorOpeningPage.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'

interface WorkspaceProject {
  id: string
  name: string
}

interface ProjectList { items: WorkspaceProject[] }

const selectedProject = ref<WorkspaceProject | null>(null)
const { apiCall, loading } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const projects = ref<WorkspaceProject[]>([])
const loadError = ref('')
const busy = computed(() => loading.value > 0)

async function loadProjects(): Promise<void> {
  loadError.value = ''
  try {
    const result = await apiCall<ProjectList>(client => client.get(workspaceEndpoints.projects()), true)
    projects.value = Array.isArray(result.items) ? result.items : []
  } catch (error) {
    loadError.value = workspaceErrorMessage(
      error,
      t('training_workspace.projectSelector.loadError', '无法加载训练项目，请重试'),
    )
  }
}

let reservedTab: Window | null = null
function takeEditorTab(): Window | null { const tab = reservedTab; reservedTab = null; return tab }
function closeProject(): void { closeEditorPreparationTab(reservedTab); reservedTab = null; selectedProject.value = null }
function openProject(project: WorkspaceProject): void {
  if (selectedProject.value) return
  reservedTab = reserveEditorPreparationTab(t('training_workspace.editor.progress.title', '正在打开编辑器'), t('training_workspace.editor.progress.reservedHint', '工作区正在原页面准备，就绪后将自动打开编辑器。'))
  selectedProject.value = project
}
onBeforeUnmount(closeProject)

onMounted(loadProjects)
</script>

<style scoped>
.workspace-project-selector {
  max-width: var(--sm-page-max-width, 1600px);
}

.workspace-project-selector__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 16px;
}
</style>
