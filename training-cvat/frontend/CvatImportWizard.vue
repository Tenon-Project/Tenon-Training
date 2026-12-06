<script setup lang="ts">
import { computed, onMounted, reactive, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import CvatImportConnectionStep from './components/CvatImportConnectionStep.vue'
import CvatImportProgress from './components/CvatImportProgress.vue'
import CvatImportResourceStep from './components/CvatImportResourceStep.vue'
import CvatImportReviewStep from './components/CvatImportReviewStep.vue'
import CvatImportSummaryCard from './components/CvatImportSummaryCard.vue'
import CvatImportTemplateStep from './components/CvatImportTemplateStep.vue'
import { cvatEndpoints } from './composables/cvatEndpoints.ts'
import { useCvatApi } from './composables/useCvatApi.ts'
import { useCvatI18n } from './composables/useCvatI18n.ts'
import type {
  CvatConnectionSummary,
  CvatResourceSummary,
  CvatTemplateSummary,
} from './cvatImportTypes.ts'

interface Items<T> { items: T[] }
interface TestResult { health: { version: string }; templates: CvatTemplateSummary[] }
interface CreatedRun { id: string }

const props = defineProps<{ projectId: string }>()
const route = useRoute()
const router = useRouter()
const { apiCall, loading } = useCvatApi()
const { t } = useCvatI18n()

const projectId = computed(() => props.projectId)
const step = shallowRef(1)
const submitting = shallowRef(false)
const connectionsLoaded = shallowRef(false)
const connectionsLoadError = shallowRef(false)
const connectionChecking = shallowRef(false)
const connectionValidationError = shallowRef(false)
const connectionValidationComplete = shallowRef(false)
const connectionHealthVersion = shallowRef('')
const tasksLoading = shallowRef(false)
const tasksLoadError = shallowRef(false)
const connections = shallowRef<CvatConnectionSummary[]>([])
const projects = shallowRef<CvatResourceSummary[]>([])
const tasks = shallowRef<CvatResourceSummary[]>([])
const templates = shallowRef<CvatTemplateSummary[]>([])
const selectedCvatProjectId = shallowRef<number | null>(null)

const form = reactive({
  connectionId: '',
  sourceKind: 'project' as 'project' | 'task',
  sourceId: 0,
  templateId: '',
  datasetName: '',
  version: 'v1',
})

const busy = computed(() => loading.value > 0)
const selectedConnection = computed(() => connections.value.find(item => item.id === form.connectionId) || null)
const selectedProject = computed(() => projects.value.find(item => item.id === Number(selectedCvatProjectId.value)) || null)
const selectedTask = computed(() => tasks.value.find(item => item.id === Number(form.sourceId)) || null)
const selectedResource = computed(() => form.sourceKind === 'project' ? selectedProject.value : selectedTask.value)
const selectedTemplate = computed(() => templates.value.find(item => item.id === form.templateId) || null)
const selectedResourceId = computed(() => form.sourceKind === 'project'
  ? Number(selectedCvatProjectId.value || 0)
  : Number(form.sourceId || 0))
const canSubmit = computed(() => Boolean(
  form.connectionId
  && selectedResourceId.value > 0
  && form.templateId
  && form.datasetName.trim()
  && form.version.trim(),
))
const recordsUrl = computed(() =>
  `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports`,
)
const progressItems = computed(() => [
  {
    title: t('training_cvat.wizard.steps.connection.title', '验证连接'),
    description: t('training_cvat.wizard.steps.connection.description', '选择当前项目的 CVAT 连接'),
    summary: connectionValidationComplete.value ? selectedConnection.value?.name || '' : '',
  },
  {
    title: t('training_cvat.wizard.steps.resource.title', '选择数据'),
    description: t('training_cvat.wizard.steps.resource.description', '选择整个 Project 或单个 Task'),
    summary: step.value > 2 ? selectedResource.value?.name || '' : '',
  },
  {
    title: t('training_cvat.wizard.steps.template.title', '训练模板'),
    description: t('training_cvat.wizard.steps.template.description', '选择数据布局和训练入口'),
    summary: step.value > 3 ? selectedTemplate.value?.display_name || '' : '',
  },
  {
    title: t('training_cvat.wizard.steps.review.title', '确认导入'),
    description: t('training_cvat.wizard.steps.review.description', '命名数据集版本'),
    summary: step.value === 4 && form.datasetName ? `${form.datasetName} / ${form.version}` : '',
  },
])
const reviewSummary = computed(() => ({
  connection: selectedConnection.value?.name || t('training_cvat.common.notSelected', '未选择'),
  resource: selectedResource.value?.name || t('training_cvat.common.notSelected', '未选择'),
  resourceKind: form.sourceKind === 'project'
    ? t('training_cvat.wizard.resourceKind.project', '完整 Project')
    : t('training_cvat.wizard.resourceKind.task', '单个 Task'),
  template: selectedTemplate.value?.display_name || t('training_cvat.common.notSelected', '未选择'),
}))

async function loadConnections() {
  try {
    const result = await apiCall<Items<CvatConnectionSummary>>(client =>
      client.get(cvatEndpoints.connections(projectId.value)),
    )
    if (!result || !Array.isArray(result.items)) throw new Error('CVAT connections response unavailable')
    connections.value = result.items.filter(item => item.enabled)
    const requestedConnectionId = typeof route.query.connectionId === 'string' ? route.query.connectionId : ''
    if (requestedConnectionId && connections.value.some(item => item.id === requestedConnectionId)) {
      form.connectionId = requestedConnectionId
    }
    connectionsLoadError.value = false
  } catch {
    connections.value = []
    connectionsLoadError.value = true
  } finally {
    connectionsLoaded.value = true
  }
}

function resetConnectionSelection() {
  connectionValidationComplete.value = false
  connectionValidationError.value = false
  connectionHealthVersion.value = ''
  projects.value = []
  tasks.value = []
  templates.value = []
  selectedCvatProjectId.value = null
  form.sourceId = 0
  form.templateId = ''
}

async function validateConnection() {
  if (!form.connectionId || connectionChecking.value) return
  resetConnectionSelection()
  connectionChecking.value = true
  try {
    const [tested, catalog] = await Promise.all([
      apiCall<TestResult>(client =>
        client.post(cvatEndpoints.connectionTest(projectId.value, form.connectionId), {}),
      ),
      apiCall<Items<CvatResourceSummary>>(client =>
        client.get(cvatEndpoints.projects(projectId.value, form.connectionId)),
      ),
    ])
    if (
      !tested
      || !catalog
      || !tested.health
      || typeof tested.health.version !== 'string'
      || !Array.isArray(tested.templates)
      || !Array.isArray(catalog.items)
    ) {
      throw new Error('CVAT validation response unavailable')
    }
    templates.value = tested.templates
    projects.value = catalog.items
    connectionHealthVersion.value = tested.health?.version || ''
    connectionValidationComplete.value = true
    if (templates.value.length === 1) form.templateId = templates.value[0].id
  } catch {
    connectionValidationError.value = true
  } finally {
    connectionChecking.value = false
  }
}

async function loadTasks() {
  tasks.value = []
  form.sourceId = 0
  tasksLoadError.value = false
  if (form.sourceKind !== 'task' || !selectedCvatProjectId.value || !form.connectionId) return
  tasksLoading.value = true
  try {
    const result = await apiCall<Items<CvatResourceSummary>>(client => client.get(
      cvatEndpoints.tasks(projectId.value, form.connectionId, selectedCvatProjectId.value!),
    ))
    if (!result || !Array.isArray(result.items)) throw new Error('CVAT tasks response unavailable')
    tasks.value = result.items
  } catch {
    tasksLoadError.value = true
  } finally {
    tasksLoading.value = false
  }
}

function continueToResources() {
  if (!connectionValidationComplete.value || !templates.value.length) return
  step.value = 2
}

function confirmResource() {
  if (!selectedResource.value) return
  form.sourceId = selectedResourceId.value
  if (!form.datasetName) form.datasetName = selectedResource.value.name
  step.value = 3
}

function confirmTemplate() {
  if (!selectedTemplate.value) return
  step.value = 4
}

async function submitImport() {
  if (!canSubmit.value || submitting.value) return
  submitting.value = true
  try {
    const response = await apiCall<CreatedRun>(client => client.post(cvatEndpoints.imports(projectId.value), {
      connection_id: form.connectionId,
      source_kind: form.sourceKind,
      source_id: form.sourceId,
      template_id: form.templateId,
      dataset_name: form.datasetName.trim(),
      version: form.version.trim(),
    }))
    if (response?.id) {
      await router.push(
        `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports/${encodeURIComponent(response.id)}`,
      )
    }
  } finally {
    submitting.value = false
  }
}

watch(() => form.connectionId, resetConnectionSelection)
watch(
  [() => form.sourceKind, selectedCvatProjectId],
  () => {
    if (form.sourceKind === 'project') {
      tasks.value = []
      tasksLoadError.value = false
      form.sourceId = 0
      return
    }
    void loadTasks()
  },
)
onMounted(loadConnections)
</script>

<template>
  <v-container fluid class="cvat-wizard pa-0">
    <header class="cvat-wizard-header mb-6">
      <div>
        <h1 class="text-h4 mb-0">{{ t('training_cvat.wizard.title', '从 CVAT 导入训练数据') }}</h1>
      </div>
      <v-btn variant="text" prepend-icon="mdi-history" :to="recordsUrl">{{ t('training_cvat.common.actions.viewRecords', '查看导入记录') }}</v-btn>
    </header>

    <CvatImportProgress :current-step="step" :items="progressItems" />

    <div class="cvat-wizard__content mt-4">
      <v-card variant="outlined" class="cvat-wizard__main-card">
        <v-card-text>
        <CvatImportConnectionStep
          v-if="step === 1"
          v-model="form.connectionId"
          :project-id="projectId"
          :connections="connections"
          :loaded="connectionsLoaded"
          :busy="busy"
          :checking="connectionChecking"
          :load-error="connectionsLoadError"
          :validation-error="connectionValidationError"
          :validation-complete="connectionValidationComplete"
          :health-version="connectionHealthVersion"
          :template-count="templates.length"
          @validate="validateConnection"
          @next="continueToResources"
          @retry="loadConnections"
        />

        <CvatImportResourceStep
          v-else-if="step === 2"
          v-model:source-kind="form.sourceKind"
          v-model:project-id="selectedCvatProjectId"
          v-model:task-id="form.sourceId"
          :projects="projects"
          :tasks="tasks"
          :busy="busy"
          :tasks-loading="tasksLoading"
          :tasks-error="tasksLoadError"
          @back="step = 1"
          @next="confirmResource"
          @retry-tasks="loadTasks"
        />

        <CvatImportTemplateStep
          v-else-if="step === 3"
          v-model="form.templateId"
          :templates="templates"
          @back="step = 2"
          @next="confirmTemplate"
        />

        <CvatImportReviewStep
          v-else
          v-model:dataset-name="form.datasetName"
          v-model:version="form.version"
          :summary="reviewSummary"
          :can-submit="canSubmit"
          :submitting="submitting"
          @back="step = 3"
          @submit="submitImport"
        />
        </v-card-text>
      </v-card>

      <CvatImportSummaryCard
        :summary="reviewSummary"
        :connection="selectedConnection"
        :resource="selectedResource"
        :template="selectedTemplate"
        :connection-validated="connectionValidationComplete"
        :resource-selected="Boolean(selectedResource)"
        :template-selected="Boolean(selectedTemplate)"
        :health-version="connectionHealthVersion"
        :dataset-name="form.datasetName"
        :version="form.version"
      />
    </div>
  </v-container>
</template>

<style scoped>
.cvat-wizard {
  width: min(100%, var(--sm-page-max-width, 1600px));
  margin-inline: auto;
}

.cvat-wizard :deep(.v-btn) {
  min-height: 44px;
}

.cvat-wizard-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
}

.cvat-wizard-note {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 6px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
  font-size: 0.925rem;
}

.cvat-wizard__content {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 340px);
  align-items: start;
  gap: 16px;
}

.cvat-wizard__main-card,
.cvat-wizard :deep(.v-card--variant-outlined) {
  background: rgb(var(--v-theme-surface));
}

.cvat-wizard :deep(.v-btn__content) {
  text-transform: none;
}

@media (max-width: 599px) {
  .cvat-wizard-header {
    flex-direction: column;
    gap: 12px;
  }

  .cvat-wizard-header :deep(.v-btn) {
    width: 100%;
  }

  .cvat-wizard__content {
    grid-template-columns: 1fr;
  }
}
</style>
