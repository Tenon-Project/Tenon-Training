<script setup lang="ts">
import { cvatProjectSettingsUrl } from './composables/cvatProjectSettings.ts'
import { computed, nextTick, onBeforeUnmount, reactive, shallowRef, watch } from 'vue'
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
interface CreatedRun { id: string; dataset_name?: string; requested_version?: string; status?: string }
interface SubmittedRun { id: string; dataset_name: string; requested_version: string; status: string }

const props = withDefaults(defineProps<{ projectId: string; embedded?: boolean; initialImport?: { runId: string; parameters: Record<string, string | number>; replaceRun?: boolean; target?: { datasetId: string; versionId: string; branchId: string } } }>(), { embedded: false })
const emit = defineEmits<{ (event: 'submitted', run: SubmittedRun): void }>()
const route = useRoute()
const router = useRouter()
const { apiCall, loading } = useCvatApi()
const { t } = useCvatI18n()

const projectId = computed(() => props.projectId)
const step = shallowRef(1)
const submitting = shallowRef(false)
const hydrating = shallowRef(false)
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
  connectionValidationComplete.value && selectedConnection.value && selectedResource.value && selectedTemplate.value
  && selectedResourceId.value > 0 && form.sourceId === selectedResourceId.value
  && form.templateId
  && form.datasetName.trim()
  && form.version.trim()
  && (!props.initialImport?.target || (form.connectionId === props.initialImport.parameters.connection_id
    && form.sourceKind === props.initialImport.parameters.source_kind && form.sourceId === Number(props.initialImport.parameters.source_id)
    && form.datasetName === props.initialImport.parameters.dataset_name && form.templateId === props.initialImport.parameters.template_id)),
))
const recordsUrl = computed(() =>
  `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports`,
)
const connectionsUrl = computed(() =>
  cvatProjectSettingsUrl(projectId.value),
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

let scope = 0
let connectionSerial = 0
let validationSerial = 0
let taskSerial = 0

async function loadCatalog(endpoint: (page: number) => string, current: () => boolean) {
  const rows = new Map<number, CvatResourceSummary>()
  for (let page = 1; current(); page++) {
    const response = await apiCall<Items<CvatResourceSummary> & { next_page?: number | null; count?: number }>(
      client => client.get(endpoint(page)),
    )
    if (!current()) break
    if (!response || !Array.isArray(response.items)) throw new Error('CVAT catalog unavailable')
    const before = rows.size
    for (const resource of response.items) {
      if (!Number.isSafeInteger(resource.id) || resource.id <= 0 || typeof resource.name !== 'string') {
        throw new Error('Invalid CVAT resource')
      }
      rows.set(resource.id, resource)
    }
    if (response.next_page == null) break
    if (response.next_page !== page + 1 || rows.size === before || !Number.isSafeInteger(response.count)
      || page >= (response.count ?? 0)) throw new Error('Invalid CVAT pagination')
  }
  return [...rows.values()]
}

async function loadConnections() {
  const serial = ++connectionSerial
  try {
    const result = await apiCall<Items<CvatConnectionSummary>>(client =>
      client.get(cvatEndpoints.connections(projectId.value)),
    )
    if (serial !== connectionSerial) return
    if (!result || !Array.isArray(result.items)) throw new Error('CVAT connections response unavailable')
    connections.value = result.items.filter(item => item.enabled && (!props.initialImport?.target || item.id === props.initialImport.parameters.connection_id))
    const requestedConnectionId = typeof route.query.connectionId === 'string' ? route.query.connectionId : ''
    if (requestedConnectionId && connections.value.some(item => item.id === requestedConnectionId)) {
      form.connectionId = requestedConnectionId
    }
    connectionsLoadError.value = false
  } catch {
    if (serial !== connectionSerial) return
    connections.value = []
    connectionsLoadError.value = true
  } finally {
    if (serial === connectionSerial) connectionsLoaded.value = true
  }
}

function resetConnectionSelection() {
  ++validationSerial
  ++taskSerial
  connectionChecking.value = tasksLoading.value = tasksLoadError.value = false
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
  const serial = validationSerial
  connectionChecking.value = true
  try {
    const [tested, catalog] = await Promise.all([
      apiCall<TestResult>(client =>
        client.post(cvatEndpoints.connectionTest(projectId.value, form.connectionId), {}),
      ),
      loadCatalog(page => cvatEndpoints.projects(projectId.value, form.connectionId, page), () => serial === validationSerial),
    ])
    if (serial !== validationSerial) return
    if (
      !tested
      || !tested.health
      || typeof tested.health.version !== 'string'
      || !Array.isArray(tested.templates)
    ) {
      throw new Error('CVAT validation response unavailable')
    }
    templates.value = tested.templates
    projects.value = catalog
    connectionHealthVersion.value = tested.health?.version || ''
    connectionValidationComplete.value = true
    if (templates.value.length === 1) form.templateId = templates.value[0].id
  } catch {
    if (serial === validationSerial) connectionValidationError.value = true
  } finally {
    if (serial === validationSerial) connectionChecking.value = false
  }
}

async function loadTasks() {
  const serial = ++taskSerial
  tasksLoading.value = false
  tasks.value = []
  form.sourceId = 0
  tasksLoadError.value = false
  if (form.sourceKind !== 'task' || !selectedCvatProjectId.value || !form.connectionId) return
  tasksLoading.value = true
  try {
    const selected = selectedCvatProjectId.value
    const result = await loadCatalog(
      page => cvatEndpoints.tasks(projectId.value, form.connectionId, selected, page),
      () => serial === taskSerial,
    )
    if (serial === taskSerial) tasks.value = result
  } catch {
    if (serial === taskSerial) tasksLoadError.value = true
  } finally {
    if (serial === taskSerial) tasksLoading.value = false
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
  const generation = scope
  submitting.value = true
  try {
    const response = await apiCall<CreatedRun>(client => client.post(props.initialImport?.target && !props.initialImport.replaceRun ? cvatEndpoints.updateDatasetImport(projectId.value, props.initialImport.target.datasetId, props.initialImport.target.versionId) : props.initialImport ? cvatEndpoints.modifyImport(projectId.value, props.initialImport.runId) : cvatEndpoints.imports(projectId.value), {
      connection_id: form.connectionId,
      source_kind: form.sourceKind,
      source_id: form.sourceId,
      template_id: form.templateId,
      dataset_name: form.datasetName.trim(),
      version: form.version.trim(),
      ...(props.initialImport?.target && !props.initialImport.replaceRun ? { branch_id: props.initialImport.target.branchId } : {}),
    }))
    if (generation === scope && response?.id) {
      if (props.embedded) {
        emit('submitted', {
          id: response.id,
          dataset_name: response.dataset_name || form.datasetName.trim(),
          requested_version: response.requested_version || form.version.trim(),
          status: response.status || 'queued',
        })
        return
      }
      await router.push(
        `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports/${encodeURIComponent(response.id)}`,
      )
    }
  } finally {
    if (generation === scope) submitting.value = false
  }
}

watch(() => form.connectionId, () => { if (!hydrating.value) resetConnectionSelection() })
watch([() => form.sourceKind, selectedCvatProjectId], () => { if (!hydrating.value) void loadTasks() })
async function restoreImport(generation: number) {
  const seed = props.initialImport?.parameters
  if (!seed) return
  hydrating.value = true
  form.datasetName = String(seed.dataset_name || '')
  form.version = String(seed.version || 'v1')
  const connectionId = String(seed.connection_id || '')
  const resourceId = Number(seed.source_id)
  try {
    await loadConnections()
    if (generation !== scope || !connections.value.some(connection => connection.id === connectionId)) return
    form.connectionId = connectionId
    await validateConnection()
    if (generation !== scope || !connectionValidationComplete.value) return
    step.value = 2
    form.sourceKind = seed.source_kind === 'task' ? 'task' : 'project'
    if (form.sourceKind === 'project') {
      if (!projects.value.some(project => project.id === resourceId)) return
      selectedCvatProjectId.value = resourceId
    } else {
      for (const project of projects.value) {
        if (generation !== scope) return
        try {
          const rows = await loadCatalog(page => cvatEndpoints.tasks(projectId.value, connectionId, project.id, page), () => generation === scope)
          if (!rows.some(task => task.id === resourceId)) continue
          selectedCvatProjectId.value = project.id
          tasks.value = rows
          break
        } catch { /* Continue to the next accessible project. */ }
      }
      if (!selectedCvatProjectId.value) return
    }
    if (generation !== scope) return
    form.sourceId = resourceId
    step.value = 3
    const templateId = String(seed.template_id || '')
    if (!templates.value.some(template => template.id === templateId)) return
    form.templateId = templateId
    step.value = 4
  } finally {
    await nextTick()
    if (generation === scope) hydrating.value = false
  }
}

watch(projectId, () => {
  ++scope
  step.value = 1
  connectionsLoaded.value = connectionsLoadError.value = submitting.value = false
  connections.value = []
  Object.assign(form, { connectionId: '', sourceKind: 'project', datasetName: '', version: 'v1' })
  resetConnectionSelection()
  if (props.initialImport) void restoreImport(scope)
  else { hydrating.value = false; void loadConnections() }
}, { immediate: true })
onBeforeUnmount(() => {
  ++scope
  ++connectionSerial
  ++validationSerial
  ++taskSerial
})
</script>

<template>
  <v-container fluid class="cvat-wizard pa-0" :class="{ 'cvat-wizard--embedded': props.embedded }">
    <header v-if="!props.embedded" class="cvat-wizard-header mb-6">
      <div>
        <h1 class="text-h4 mb-0">{{ t('training_cvat.wizard.title', '从 CVAT 导入训练数据') }}</h1>
      </div>
      <v-btn variant="text" prepend-icon="mdi-history" :to="recordsUrl">{{ t('training_cvat.common.actions.viewRecords', '查看导入记录') }}</v-btn>
    </header>
    <div v-else class="cvat-wizard__embedded-bar mb-3">
      <v-btn variant="text" size="small" prepend-icon="mdi-cog-outline" :to="connectionsUrl">
        {{ t('training_cvat.connectionStep.actions.manage', '管理连接') }}
      </v-btn>
      <v-btn variant="text" size="small" prepend-icon="mdi-history" :to="recordsUrl">
        {{ t('training_cvat.common.actions.viewRecords', '查看导入记录') }}
      </v-btn>
    </div>

    <v-progress-linear v-if="hydrating" indeterminate class="mb-3" />
    <v-alert v-if="props.initialImport?.target && !hydrating && (!connectionValidationComplete || !selectedResource || !selectedTemplate)" type="warning" variant="tonal" class="mb-3">{{ t('training_cvat.wizard.updateUnavailable', '无法验证原导入连接或数据来源，请检查连接并重试。') }}</v-alert>
    <CvatImportProgress :current-step="step" :items="progressItems" />

    <div v-if="!hydrating" class="cvat-wizard__content mt-4">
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
          @validate="props.initialImport?.target ? restoreImport(scope) : validateConnection()"
          @next="continueToResources"
          @retry="props.initialImport?.target ? restoreImport(scope) : loadConnections()"
        />

        <CvatImportResourceStep
          v-else-if="step === 2"
          v-model:source-kind="form.sourceKind"
          v-model:project-id="selectedCvatProjectId"
          v-model:task-id="form.sourceId"
          :projects="props.initialImport?.target ? projects.filter(project => project.id === selectedCvatProjectId) : projects"
          :tasks="props.initialImport?.target ? tasks.filter(task => task.id === Number(props.initialImport?.parameters.source_id)) : tasks"
          :source-locked="Boolean(props.initialImport?.target)"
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
          :templates="props.initialImport?.target ? templates.filter(template => template.id === props.initialImport?.parameters.template_id) : templates"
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
          :name-readonly="Boolean(props.initialImport?.target)"
          @back="step = 3"
          @submit="submitImport"
        />
        </v-card-text>
      </v-card>

      <CvatImportSummaryCard
        v-if="!props.embedded"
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

.cvat-wizard--embedded {
  width: 100%;
}

.cvat-wizard--embedded .cvat-wizard__content {
  grid-template-columns: minmax(0, 1fr);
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
