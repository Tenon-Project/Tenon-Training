<template>
  <v-menu v-if="tools.length || canManage" v-model="opened">
    <template #activator="{ props: activatorProps }">
      <v-btn v-bind="activatorProps" icon="mdi-dots-horizontal" variant="text" size="small"
        :disabled="navigating" :aria-label="t('training_core.projectDetail.tools.label')"
        :title="t('training_core.projectDetail.tools.label')" />
    </template>
    <v-list density="compact" :aria-label="t('training_core.projectDetail.tools.label')">
      <v-list-item v-for="tool in tools" :key="tool.id" :value="tool.id" :title="t(tool.label)"
        :prepend-icon="tool.icon" :disabled="navigating" @click="openTool(tool)" />
      <v-divider v-if="tools.length && canManage" class="my-1" />
      <v-list-item v-if="canManage" value="delete-project" prepend-icon="mdi-delete-outline" class="text-error"
        :disabled="navigating" :title="t('training_core.projectDetail.actions.deleteProject', '删除项目')" @click="requestDelete" />
    </v-list>
  </v-menu>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

type ProjectToolId = 'search' | 'reports' | 'models' | 'hpo' | 'pipelines' | 'lineage'

interface ProjectTool {
  id: ProjectToolId
  path: string
  permission: string
  label: string
  icon: string
}

interface ScopedProjectTool extends ProjectTool {
  projectId: string
}

const PROJECT_TOOLS: readonly ProjectTool[] = [
  { id: 'search', path: 'runs/search', permission: 'tracking.read', label: 'training_core.runSearch.title', icon: 'mdi-magnify' },
  { id: 'reports', path: 'reports', permission: 'report.read', label: 'training_core.reports.title', icon: 'mdi-file-document-multiple-outline' },
  { id: 'models', path: 'models', permission: 'model.read', label: 'training_core.modelRegistry.title', icon: 'mdi-archive-eye-outline' },
  { id: 'hpo', path: 'hpo', permission: 'hpo.read', label: 'training_core.hpo.title', icon: 'mdi-tune-vertical' },
  { id: 'pipelines', path: 'pipelines', permission: 'pipeline.read', label: 'training_core.pipelines.title', icon: 'mdi-sitemap' },
  { id: 'lineage', path: 'lineage', permission: 'dataset.governance.read', label: 'training_core.datasetGovernance.lineage.title', icon: 'mdi-graph-outline' },
]

const props = withDefaults(defineProps<{ projectId: string; readable: boolean; canManage?: boolean }>(), { canManage: false })
const emit = defineEmits<{ remove: [] }>()
const router = useRouter()
const { hasPermission, showError } = useTrainingApi()
const { t } = useTrainingI18n()
const opened = ref(false)
const navigating = ref(false)
let navigationVersion = 0
let destroyed = false
const tools = computed(() => props.readable && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(props.projectId)
  ? PROJECT_TOOLS.filter(tool => hasPermission(`plugin.training-core.${tool.permission}`)).map(tool => ({ ...tool, projectId: props.projectId }))
  : [])

watch(() => [props.projectId, props.readable, tools.value.map(tool => tool.id).join(',')], () => {
  opened.value = false
  navigating.value = false
  navigationVersion++
}, { flush: 'sync' })

onBeforeUnmount(() => { destroyed = true; navigationVersion++ })

function requestDelete(): void {
  if (!props.canManage || navigating.value) return
  opened.value = false
  emit('remove')
}

/** 仅导航到当前项目仍有权读取的正式页面。 */
async function openTool(target: ScopedProjectTool): Promise<void> {
  const tool = tools.value.find(candidate => candidate.id === target.id && candidate.projectId === target.projectId)
  if (destroyed || !tool || navigating.value) return
  const projectId = props.projectId
  const version = ++navigationVersion
  opened.value = false
  navigating.value = true
  try {
    await router.push(`/plugins/training-core/projects/${encodeURIComponent(projectId)}/${tool.path}`)
  } catch {
    if (version === navigationVersion && props.readable && projectId === props.projectId && tools.value.some(candidate => candidate.id === target.id)) {
      showError(t('training_core.projectDetail.tools.openFailed'))
    }
  } finally {
    if (version === navigationVersion) navigating.value = false
  }
}
</script>
