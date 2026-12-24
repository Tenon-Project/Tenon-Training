<template>
  <v-container
    fluid
    class="training-pipeline-editor pa-0"
    :class="`training-pipeline-editor--mobile-tab-${mobileTab}`"
  >
    <div v-if="loading && !pipeline" class="training-pipeline-editor__loading pa-4" role="status">
      <v-skeleton-loader type="heading, divider, image" class="w-100" />
    </div>

    <section v-else-if="loadError" class="training-pipeline-editor__state">
      <v-icon icon="mdi-alert-circle-outline" size="42" color="error" />
      <h1>{{ t('training_core.pipelines.editor.loadFailedTitle') }}</h1>
      <p>{{ loadErrorMessage }}</p>
      <v-btn v-if="loadError === 'failed'" color="primary" variant="tonal" :loading="loading" @click="loadPipeline">
        {{ t('training_core.pipelines.retry') }}
      </v-btn>
      <v-btn v-else color="primary" variant="tonal" @click="goBack">{{ t('training_core.common.actions.back') }}</v-btn>
    </section>

    <template v-else-if="pipeline">
      <header class="training-pipeline-editor__header">
        <div class="training-pipeline-editor__heading">
          <v-btn
            icon="mdi-arrow-left"
            variant="text"
            size="small"
            :title="t('training_core.common.actions.back')"
            :aria-label="t('training_core.common.actions.back')"
            @click="goBack"
          />
          <div class="training-pipeline-editor__heading-copy">
            <nav class="training-pipeline-editor__breadcrumb" :aria-label="t('training_core.pipelines.editor.breadcrumbAria')">
              <span>{{ t('training_core.pipelines.editor.breadcrumbTraining') }}</span>
              <span aria-hidden="true">/</span>
              <span>{{ projectName || t('training_core.pipelines.editor.projectFallback') }}</span>
              <span aria-hidden="true">/</span>
              <span>{{ t('training_core.pipelines.editor.breadcrumbEdit') }}</span>
            </nav>
            <div class="training-pipeline-editor__title-line">
              <h1>{{ draftName || t('training_core.pipelines.editor.untitled') }}</h1>
              <v-chip size="small" variant="tonal" :color="draftStateColor">
                {{ draftStateLabel }}
              </v-chip>
              <span class="training-pipeline-editor__version text-caption">{{ t('training_core.pipelines.versionValue', { value: pipeline.version }) }}</span>
              <span class="training-pipeline-editor__saved text-caption">
                {{ isDirty ? t('training_core.pipelines.editor.unsaved') : t('training_core.pipelines.editor.savedAt', { value: formatDateTime(pipeline.updated_at || pipeline.created_at) }) }}
              </span>
            </div>
          </div>
        </div>

        <div class="training-pipeline-editor__actions">
          <v-btn variant="outlined" :loading="validating" @click="validateDraft">
            {{ t('training_core.pipelines.editor.validate') }}
          </v-btn>
          <v-btn v-if="canWrite" variant="outlined" :loading="saving" :disabled="!isDirty" @click="savePipeline">
            {{ t('training_core.pipelines.editor.saveVersion') }}
          </v-btn>
          <v-btn
            v-if="canRun"
            color="primary"
            variant="flat"
            prepend-icon="mdi-play"
            :loading="running"
            :disabled="!draftReadyToRun || isDirty || validationErrors.length > 0"
            @click="triggerRun"
          >{{ t('training_core.pipelines.run') }}</v-btn>
        </div>
      </header>

      <v-alert v-if="actionError" type="error" variant="tonal" density="compact" closable class="mb-4" @click:close="actionError = ''">
        {{ actionError }}
      </v-alert>
      <v-alert v-if="referencesWarning || supportingDataWarning" type="warning" variant="tonal" density="compact" class="mb-4" data-test="pipeline-references-warning">
        <div class="d-flex align-center justify-space-between flex-wrap ga-3">
          <div>
            <div>{{ t('training_core.pipelines.editor.referencesLoadWarning') }}</div>
            <div v-if="failedReferenceSummary" class="text-caption mt-1">
              {{ t('training_core.pipelines.editor.referencesLoadDetail', '以下辅助数据加载失败：{items}', { items: failedReferenceSummary }) }}
            </div>
          </div>
          <v-btn variant="text" color="warning" :loading="retryingSupportingData" @click="retrySupportingData">
            {{ t('training_core.common.actions.retry') }}
          </v-btn>
        </div>
      </v-alert>

      <v-tabs v-model="mobileTab" class="training-pipeline-editor__mobile-tabs" color="primary" density="compact">
        <v-tab value="canvas">{{ t('training_core.pipelines.editor.canvasTab') }}</v-tab>
        <v-tab value="nodes">{{ t('training_core.pipelines.editor.nodesTab') }}</v-tab>
        <v-tab value="validation">{{ t('training_core.pipelines.editor.validationTab') }}</v-tab>
      </v-tabs>

      <div class="training-pipeline-editor__workspace">
        <div class="training-pipeline-editor__library-region">
          <PipelineNodeLibrary :can-write="canWrite" @add="addLibraryNode" />
        </div>

        <div class="training-pipeline-editor__canvas-region">
          <PipelineEditorCanvas
            :steps="draftSteps"
            :edges="draftEdges"
            :conditionals="conditionals"
            :selected-step-id="selectedStepId"
            :can-write="canWrite"
            @select="selectStep"
            @add-edge="openEdgeDialog"
            @remove-selected="removeSelectedStep"
          />
        </div>

        <div class="training-pipeline-editor__config-region">
          <PipelineStepConfigPanel
            :model-value="selectedStep"
            :contracts="contracts"
            :input-sources="selectedInputSources"
            :environment-options="environmentOptions"
            :dataset-options="datasetOptions"
            :secret-options="secretOptions"
            :gpu-vendors="gpuVendors"
            :gpu-maximum="gpuMaximum"
            :loading-references="loadingReferences"
            :loading-capacity="loadingCapacity"
            :can-write="canWrite"
            @update:model-value="updateSelectedStep"
            @add-contract="openContractDialog = true"
          />
          <div v-if="!selectedStep" class="training-pipeline-editor__no-selection">
            <v-icon icon="mdi-cursor-default-click-outline" size="36" />
            <strong>{{ t('training_core.pipelines.editor.selectStepTitle') }}</strong>
            <span>{{ t('training_core.pipelines.editor.selectStepHint') }}</span>
          </div>
        </div>
      </div>

      <div class="training-pipeline-editor__validation-region">
        <PipelineValidationPanel
          :errors="validationErrors"
          :warnings="validationWarnings"
          :is-valid="validationErrors.length === 0"
          :loading="validating"
          :can-validate="canWrite || Boolean(pipeline)"
          @validate="validateDraft"
        />
      </div>
    </template>

    <v-dialog v-model="edgeDialogOpen" max-width="480">
      <v-card class="training-pipeline-editor__dialog">
        <v-card-title>{{ t('training_core.pipelines.editor.addDependency') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="edgeError" type="error" density="compact" variant="tonal" class="mb-3">{{ edgeError }}</v-alert>
          <v-select v-model="edgeForm.fromStepId" :items="stepOptions" item-title="label" item-value="value" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" :label="t('training_core.pipelines.fromStep')" />
          <v-select v-model="edgeForm.toStepId" :items="stepOptions" item-title="label" item-value="value" variant="outlined" density="comfortable" hide-details="auto" required :label="t('training_core.pipelines.toStep')" />
        </v-card-text>
        <v-card-actions class="justify-center">
          <v-btn variant="text" @click="edgeDialogOpen = false">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" @click="addEdge">{{ t('training_core.common.actions.confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="openContractDialog" max-width="500">
      <v-card class="training-pipeline-editor__dialog">
        <v-card-title>{{ t('training_core.pipelines.addContract') }}</v-card-title>
        <v-card-text>
          <v-select v-model="contractForm.contract_type" :items="contractTypes" item-title="label" item-value="value" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" :label="t('training_core.pipelines.contractType')" />
          <v-text-field v-model="contractForm.name" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" :label="t('training_core.pipelines.contractName')" />
          <v-text-field v-model="contractForm.artifact_uri_pattern" variant="outlined" density="comfortable" hide-details="auto" class="mb-3" :label="t('training_core.pipelines.artifactPattern')" />
          <v-switch v-model="contractForm.required" color="primary" density="compact" hide-details :label="t('training_core.pipelines.required')" />
        </v-card-text>
        <v-card-actions class="justify-center">
          <v-btn variant="text" @click="openContractDialog = false">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" :loading="savingContract" :disabled="!contractForm.name.trim()" @click="saveContract">{{ t('training_core.common.actions.confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="openConditionalDialog" max-width="520">
      <v-card class="training-pipeline-editor__dialog">
        <v-card-title>{{ t('training_core.pipelines.addConditional') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="conditionalError" type="error" density="compact" variant="tonal" class="mb-3">{{ conditionalError }}</v-alert>
          <v-select v-model="conditionalForm.fromStepId" :items="stepOptions" item-title="label" item-value="value" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" :label="t('training_core.pipelines.fromStep')" />
          <v-select v-model="conditionalForm.toStepId" :items="stepOptions" item-title="label" item-value="value" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" :label="t('training_core.pipelines.toStep')" />
          <v-select v-model="conditionalForm.conditionType" :items="conditionTypes" item-title="label" item-value="value" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" :label="t('training_core.pipelines.conditionType')" />
          <v-text-field v-if="conditionalForm.conditionType === 'expr'" v-model="conditionalForm.conditionExpr" variant="outlined" density="comfortable" hide-details="auto" required :label="t('training_core.pipelines.conditionExpr')" />
        </v-card-text>
        <v-card-actions class="justify-center">
          <v-btn variant="text" @click="openConditionalDialog = false">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" :loading="savingConditional" @click="saveConditional">{{ t('training_core.common.actions.confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import PipelineEditorCanvas from './components/PipelineEditorCanvas.vue'
import PipelineNodeLibrary from './components/PipelineNodeLibrary.vue'
import PipelineStepConfigPanel, { type PipelineEditorOption } from './components/PipelineStepConfigPanel.vue'
import PipelineValidationPanel from './components/PipelineValidationPanel.vue'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { usePipelineEditorResource } from './composables/usePipelineEditorResource.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { loadProjectDatasetReferences } from './composables/loadProjectDatasetReferences.ts'
import { usePipelineDraftValidation } from './composables/usePipelineDraftValidation.ts'
import { resolvePipelineWarnings } from './composables/pipelineValidationFeedback.ts'
import { sameUuid as canonicalSameId } from './utils/uuid.ts'
import { formatDateTime } from './composables/useFormatting.ts'
import {
  parsePipelineCapacity,
  parsePipelineDatasetVersionList,
  parsePipelinePresetList,
  parsePipelinePresetVersionList,
  parsePipelineSecretList,
  parseProjectName,
} from './composables/pipelineReferenceParsers.ts'
import {
  parsePipelineConditionals,
  parsePipelineContracts,
  parsePipelineRunTrigger,
} from './composables/pipelineParsers.ts'
import type {
  PipelineConditional,
  PipelineDraftPayload,
  PipelineEdge,
  PipelineJobSpec,
  PipelineStep,
  PipelineStepContract,
  PipelineValidationIssue,
} from './types/pipeline.ts'

type MobileTab = 'canvas' | 'nodes' | 'validation'
type PipelineNodeKind = 'task' | 'conditional'

interface EdgeForm {
  fromStepId: string
  toStepId: string
}

interface ContractForm {
  contract_type: 'input' | 'output'
  name: string
  artifact_uri_pattern: string
  required: boolean
}

interface ConditionalForm {
  fromStepId: string
  toStepId: string
  conditionType: PipelineConditional['condition_type']
  conditionExpr: string
}

const props = defineProps<{ pipelineId: string }>()
const router = useRouter()
const { t } = useTrainingI18n()
const { apiCall, confirm, hasPermission, showSuccess } = useTrainingApi()

const editorResource = usePipelineEditorResource(apiCall, () => props.pipelineId)
const { pipeline, error: loadError, errorDetail: loadErrorDetail } = editorResource
const projectName = ref('')
const draftName = ref('')
const draftDescription = ref('')
const draftSteps = ref<PipelineStep[]>([])
const draftEdges = ref<PipelineEdge[]>([])
const conditionals = ref<PipelineConditional[]>([])
const contracts = ref<PipelineStepContract[]>([])
const selectedStepId = ref('')
const mobileTab = ref<MobileTab>('canvas')
const loading = ref(false)
const saving = ref(false)
const validating = ref(false)
const running = ref(false)
const loadErrorMessage = computed(() => {
  if (loadError.value === 'forbidden') return t('training_core.pipelines.editor.pipelineForbidden')
  if (loadError.value === 'notFound') return t('training_core.pipelines.editor.pipelineNotFound')
  if (loadError.value === 'contract') {
    const hint = t('training_core.pipelines.contractMismatchHint', '请联系管理员检查训练插件前后端版本是否一致。')
    return loadErrorDetail.value ? `${loadErrorDetail.value}（${hint}）` : hint
  }
  return t('training_core.pipelines.detailLoadFailed')
})
const actionError = ref('')
const referencesWarning = ref(false)
const supportingDataWarning = ref(false)
const failedReferenceKinds = ref<string[]>([])
const failedSupportingKinds = ref<string[]>([])
const failedReferenceSummary = computed(() => {
  const keys = Array.from(new Set([...failedReferenceKinds.value, ...failedSupportingKinds.value]))
  if (!keys.length) return ''
  const labels: Record<string, string> = {
    conditionals: t('training_core.pipelines.editor.referenceKinds.conditionals', '条件分支配置'),
    contracts: t('training_core.pipelines.editor.referenceKinds.contracts', '步骤数据契约'),
    envPresets: t('training_core.pipelines.editor.referenceKinds.envPresets', '环境预设'),
    datasets: t('training_core.pipelines.editor.referenceKinds.datasets', '数据集版本'),
    secrets: t('training_core.pipelines.editor.referenceKinds.secrets', '密钥引用'),
    capacity: t('training_core.pipelines.editor.referenceKinds.capacity', '集群容量'),
  }
  return keys.map(key => labels[key] || key).join('、')
})
const retryingSupportingData = ref(false)
const loadingReferences = ref(false)
const loadingCapacity = ref(false)
const draftValidation = usePipelineDraftValidation(apiCall, () => (
  pipeline.value?.pipeline_id
  && canonicalSameId(pipeline.value.pipeline_id, props.pipelineId)
    ? { pipelineId: pipeline.value.pipeline_id, draft: buildUpdatePayload() }
    : null
))
const { errors: serverValidationErrors, warnings: serverValidationWarnings } = draftValidation

const environmentOptions = ref<PipelineEditorOption[]>([])
const datasetOptions = ref<PipelineEditorOption[]>([])
const secretOptions = ref<PipelineEditorOption[]>([])
const gpuVendors = ref<PipelineEditorOption[]>([])
const gpuMaximum = ref(1)

const edgeDialogOpen = ref(false)
const edgeError = ref('')
const edgeForm = ref<EdgeForm>({ fromStepId: '', toStepId: '' })
const openContractDialog = ref(false)
const savingContract = ref(false)
const contractForm = ref<ContractForm>({ contract_type: 'output', name: '', artifact_uri_pattern: '', required: true })
const openConditionalDialog = ref(false)
const savingConditional = ref(false)
const conditionalError = ref('')
const conditionalForm = ref<ConditionalForm>({ fromStepId: '', toStepId: '', conditionType: 'on_failure', conditionExpr: '' })

const canWrite = computed(() => hasPermission('plugin.training-core.pipeline.write'))
const canRun = computed(() => hasPermission('plugin.training-core.pipeline.run'))
const selectedStep = computed(() => draftSteps.value.find(step => step.step_id === selectedStepId.value) || null)
const selectedInputSources = computed(() => {
  const sources = new Set(draftEdges.value.filter(edge => edge.to_step_id === selectedStepId.value).map(edge => edge.from_step_id))
  return draftSteps.value.filter(step => sources.has(step.step_id))
})
const draftReadyToRun = computed(() => Boolean(
  pipeline.value?.is_valid
  && draftSteps.value.length
  && draftSteps.value.every(step => {
    const spec = step.job_spec_json as PipelineJobSpec
    const gpu = spec.gpu_request
    return Boolean(
      spec.env_preset_version_id
      && spec.entrypoint
      && gpu
      && typeof gpu === 'object'
      && typeof gpu.vendor === 'string'
      && gpu.vendor,
    )
  }),
))
const draftStateLabel = computed(() => {
  if (!pipeline.value?.is_valid) return t('training_core.pipelines.invalid')
  return draftReadyToRun.value ? t('training_core.pipelines.valid') : t('training_core.pipelines.pendingConfig')
})
const draftStateColor = computed(() => draftReadyToRun.value ? 'success' : pipeline.value?.is_valid ? 'warning' : 'error')
const stepOptions = computed(() => draftSteps.value
  .slice()
  .sort((a, b) => a.order_index - b.order_index)
  .map(step => ({ label: step.name || step.step_key, value: step.step_id })))
const contractTypes = computed(() => [
  { label: t('training_core.pipelines.contractInput'), value: 'input' as const },
  { label: t('training_core.pipelines.contractOutput'), value: 'output' as const },
])
const conditionTypes = computed(() => [
  { label: t('training_core.pipelines.condExpr'), value: 'expr' as const },
  { label: t('training_core.pipelines.condAlways'), value: 'always' as const },
  { label: t('training_core.pipelines.condOnSuccess'), value: 'on_success' as const },
  { label: t('training_core.pipelines.condOnFailure'), value: 'on_failure' as const },
])
const isDirty = computed(() => {
  if (!pipeline.value) return false
  return JSON.stringify({
    name: draftName.value,
    description: draftDescription.value,
    steps: draftSteps.value,
    edges: draftEdges.value.map(edge => ({ from_step_id: edge.from_step_id, to_step_id: edge.to_step_id })),
  }) !== JSON.stringify({
    name: pipeline.value.name,
    description: pipeline.value.description,
    steps: pipeline.value.steps,
    edges: pipeline.value.edges.map(edge => ({ from_step_id: edge.from_step_id, to_step_id: edge.to_step_id })),
  })
})

const validationErrors = computed(() => {
  const errors: string[] = []
  if (!draftSteps.value.length) errors.push(t('training_core.pipelines.editor.validationNoSteps'))
  const keys = new Set<string>()
  for (const step of draftSteps.value) {
    if (keys.has(step.step_key)) errors.push(t('training_core.pipelines.editor.validationDuplicateStep'))
    keys.add(step.step_key)
  }
  const stepIds = new Set(draftSteps.value.map(step => step.step_id))
  const incoming = new Map<string, number>()
  const adjacency = new Map<string, string[]>()
  for (const step of draftSteps.value) {
    incoming.set(step.step_id, 0)
    adjacency.set(step.step_id, [])
  }
  for (const edge of draftEdges.value) {
    if (!stepIds.has(edge.from_step_id) || !stepIds.has(edge.to_step_id)) {
      errors.push(t('training_core.pipelines.editor.validationEdgeTarget'))
      continue
    }
    if (edge.from_step_id === edge.to_step_id) {
      errors.push(t('training_core.pipelines.editor.validationSelfEdge'))
      continue
    }
    const targets = adjacency.get(edge.from_step_id) || []
    targets.push(edge.to_step_id)
    adjacency.set(edge.from_step_id, targets)
    incoming.set(edge.to_step_id, (incoming.get(edge.to_step_id) || 0) + 1)
  }
  const queue = Array.from(incoming.entries()).filter(([, count]) => count === 0).map(([id]) => id)
  let visited = 0
  while (queue.length) {
    const current = queue.shift()
    if (!current) continue
    visited += 1
    for (const target of adjacency.get(current) || []) {
      const next = (incoming.get(target) || 0) - 1
      incoming.set(target, next)
      if (next === 0) queue.push(target)
    }
  }
  if (visited !== draftSteps.value.length) errors.push(t('training_core.pipelines.editor.validationCycle'))
  for (const issue of serverValidationErrors.value) errors.push(formatValidationIssue(issue))
  return Array.from(new Set(errors))
})

const validationWarnings = computed(() => {
  const warnings: string[] = []
  for (const step of draftSteps.value) {
    const spec = step.job_spec_json as PipelineJobSpec
    const missing: string[] = []
    if (!spec.env_preset_version_id) missing.push(t('training_core.pipelines.editor.environment'))
    if (!spec.entrypoint) missing.push(t('training_core.pipelines.editor.entrypoint'))
    if (!spec.gpu_request || !spec.gpu_request.vendor) missing.push(t('training_core.pipelines.editor.resourceConfig'))
    if (missing.length) {
      warnings.push(t('training_core.pipelines.editor.validationStepIncomplete', { name: step.name || step.step_key, fields: missing.join(t('training_core.common.listSeparator')) }))
    }
  }
  return resolvePipelineWarnings({
    localWarnings: warnings,
    serverWarnings: serverValidationWarnings.value.map(formatValidationIssue),
    savedValidationError: pipeline.value?.validation_error,
    isDirty: isDirty.value,
    hasErrors: validationErrors.value.length > 0,
    savedFailureMessage: t('training_core.pipelines.editor.savedValidationFailed'),
  })
})

function formatValidationIssue(issue: PipelineValidationIssue): string {
  const stepName = draftSteps.value.find(step => step.step_key === issue.step_key)?.name
    || issue.step_key
    || t('training_core.pipelines.editor.untitled')
  switch (issue.code) {
    case 'no_steps':
      return t('training_core.pipelines.editor.validationNoSteps')
    case 'duplicate_step_key':
      return t('training_core.pipelines.editor.validationDuplicateStep')
    case 'missing_edge_step':
      return t('training_core.pipelines.editor.validationEdgeTarget')
    case 'self_edge':
      return t('training_core.pipelines.editor.validationSelfEdge')
    case 'cycle':
      return t('training_core.pipelines.editor.validationCycle')
    case 'artifact_source_not_dependency':
      return t('training_core.artifactDelivery.sourceNotDependency', { name: stepName, source: issue.from_step_key || '' })
    case 'artifact_output_not_declared':
      return t('training_core.artifactDelivery.outputNotDeclared', { source: issue.from_step_key || '', output: issue.output_name || '' })
    case 'artifact_output_multiple':
      return t('training_core.artifactDelivery.outputMultiple', { output: issue.output_name || '' })
    case 'step_incomplete': {
      const labels: Record<string, string> = {
        environment: t('training_core.pipelines.editor.environment'),
        entrypoint: t('training_core.pipelines.editor.entrypoint'),
        gpu: t('training_core.pipelines.editor.resourceConfig'),
      }
      const fields = (issue.fields || []).map(field => labels[field] || field).join(t('training_core.common.listSeparator'))
      return t('training_core.pipelines.editor.validationStepIncomplete', { name: stepName, fields })
    }
    default:
      return t('training_core.pipelines.editor.validationUnknownIssue', { code: issue.code })
  }
}

async function loadPipeline(): Promise<void> {
  loading.value = true
  loadError.value = null
  actionError.value = ''
  supportingDataWarning.value = false
  draftValidation.clear()
  try {
    const next = await editorResource.load()
    if (!next) return
    draftName.value = next.name
    draftDescription.value = next.description
    draftSteps.value = next.steps.map(step => ({ ...step, job_spec_json: { ...step.job_spec_json } }))
    draftEdges.value = next.edges.map(edge => ({ ...edge }))
    selectedStepId.value = draftSteps.value[0]?.step_id || ''
    await Promise.all([loadProjectName(next.project_id), loadConditionals(next.pipeline_id), loadReferences(next.project_id)])
    if (selectedStepId.value) await loadContracts(selectedStepId.value)
  } catch {
    pipeline.value = null
    loadError.value = 'failed'
  } finally {
    loading.value = false
  }
}

async function loadProjectName(projectId: string): Promise<void> {
  try {
    const response = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.detail(projectId)), { silent: true })
    projectName.value = parseProjectName(response)
  } catch {
    projectName.value = ''
  }
}

async function loadConditionals(pipelineId: string): Promise<void> {
  try {
    const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.conditionals(pipelineId)), { silent: true })
    conditionals.value = parsePipelineConditionals(response)
    failedSupportingKinds.value = failedSupportingKinds.value.filter(k => k !== 'conditionals')
    supportingDataWarning.value = failedSupportingKinds.value.length > 0
  } catch {
    conditionals.value = []
    if (!failedSupportingKinds.value.includes('conditionals')) {
      failedSupportingKinds.value = [...failedSupportingKinds.value, 'conditionals']
    }
    supportingDataWarning.value = true
  }
}

async function loadContracts(stepId: string): Promise<void> {
  if (!pipeline.value) return
  try {
    const response = await apiCall<unknown>(client => client.get(trainingEndpoints.pipelines.contracts(pipeline.value?.pipeline_id || '', stepId)), { silent: true })
    contracts.value = parsePipelineContracts(response)
    failedSupportingKinds.value = failedSupportingKinds.value.filter(k => k !== 'contracts')
    supportingDataWarning.value = failedSupportingKinds.value.length > 0
  } catch {
    contracts.value = []
    if (!failedSupportingKinds.value.includes('contracts')) {
      failedSupportingKinds.value = [...failedSupportingKinds.value, 'contracts']
    }
    supportingDataWarning.value = true
  }
}

let referenceRequestSerial = 0
onBeforeUnmount(() => {
  editorResource.clear()
  ++referenceRequestSerial
  draftValidation.clear()
})
async function loadReferences(projectId: string): Promise<void> {
  const serial = ++referenceRequestSerial
  loadingReferences.value = true
  loadingCapacity.value = true
  referencesWarning.value = false
  failedReferenceKinds.value = []
  const failedKinds = new Set<string>()
  const [presetResponse, datasetResponse, secretResponse, capacityResponse] = await Promise.all([
    apiCall<unknown>(client => client.get(trainingEndpoints.projects.envPresets(projectId)), { silent: true }).catch(() => null),
    loadProjectDatasetReferences(apiCall, projectId, () => serial === referenceRequestSerial).catch(() => null),
    apiCall<unknown>(client => client.get(trainingEndpoints.projects.secrets(projectId)), { silent: true }).catch(() => null),
    apiCall<unknown>(client => client.get(trainingEndpoints.clusterCapacity.get()), { silent: true }).catch(() => null),
  ])
  if (serial !== referenceRequestSerial) return
  if (!presetResponse) failedKinds.add('envPresets')
  if (!datasetResponse) failedKinds.add('datasets')
  if (!secretResponse) failedKinds.add('secrets')
  if (!capacityResponse) failedKinds.add('capacity')
  try {
    const presets = parsePipelinePresetList(presetResponse)
    const versionGroups = await Promise.all(presets.map(async preset => {
      const response = await apiCall<unknown>(client => client.get(trainingEndpoints.projects.envPresetVersions(projectId, preset.id)), { silent: true }).catch(() => null)
      if (!response) {
        failedKinds.add('envPresets')
        return []
      }
      return parsePipelinePresetVersionList(response, preset)
    }))
    if (serial !== referenceRequestSerial) return
    environmentOptions.value = versionGroups.flat()
  } catch {
    environmentOptions.value = []
    failedKinds.add('envPresets')
  }
  try {
    if (!datasetResponse) throw new Error('Dataset references unavailable')
    const versionGroups = datasetResponse.map(({dataset,versions}) => parsePipelineDatasetVersionList(
      {list:versions}, {id:dataset.id,datasetId:dataset.id,label:dataset.name},
    ))
    datasetOptions.value = versionGroups.flat()
  } catch {
    datasetOptions.value = []
    failedKinds.add('datasets')
  }
  try {
    secretOptions.value = secretResponse ? parsePipelineSecretList(secretResponse) : []
  } catch {
    secretOptions.value = []
    failedKinds.add('secrets')
  }
  try {
    const capacity = capacityResponse ? parsePipelineCapacity(capacityResponse) : null
    if (capacity) {
      gpuVendors.value = Object.entries(capacity.free_gpus_by_vendor)
        .filter(([, count]) => count > 0)
        .map(([id, count]) => ({ id, label: t('training_core.pipelines.editor.gpuVendorOption', { vendor: id, count }) }))
      gpuMaximum.value = Math.max(1, ...Object.values(capacity.free_gpus_by_vendor).map(value => Math.max(0, value)))
    }
  } catch {
    gpuVendors.value = []
    gpuMaximum.value = 1
    failedKinds.add('capacity')
  }
  failedReferenceKinds.value = Array.from(failedKinds)
  referencesWarning.value = failedReferenceKinds.value.length > 0
  loadingReferences.value = false
  loadingCapacity.value = false
}

async function retrySupportingData(): Promise<void> {
  if (!pipeline.value || retryingSupportingData.value) return
  retryingSupportingData.value = true
  referencesWarning.value = false
  supportingDataWarning.value = false
  failedReferenceKinds.value = []
  failedSupportingKinds.value = []
  try {
    await Promise.all([
      loadConditionals(pipeline.value.pipeline_id),
      loadReferences(pipeline.value.project_id),
    ])
    if (selectedStepId.value) await loadContracts(selectedStepId.value)
  } finally {
    retryingSupportingData.value = false
  }
}

function selectStep(stepId: string): void {
  selectedStepId.value = stepId
  mobileTab.value = 'canvas'
  void loadContracts(stepId)
}

function updateSelectedStep(value: PipelineStep): void {
  const index = draftSteps.value.findIndex(step => step.step_id === value.step_id)
  if (index < 0) return
  clearServerValidation()
  draftSteps.value = draftSteps.value.map((step, itemIndex) => itemIndex === index ? value : step)
}

function addLibraryNode(kind: PipelineNodeKind): void {
  if (kind === 'conditional') {
    openConditionalDialogForDraft()
    return
  }
  const nextIndex = draftSteps.value.length + 1
  const step: PipelineStep = {
    step_id: `local-step-${Date.now()}-${nextIndex}`,
    step_key: `step-${nextIndex}`,
    name: t('training_core.pipelines.editor.newTaskName', { number: nextIndex }),
    description: '',
    job_spec_json: {},
    retry_limit: 0,
    order_index: draftSteps.value.length,
  }
  draftSteps.value = [...draftSteps.value, step]
  clearServerValidation()
  selectedStepId.value = step.step_id
  mobileTab.value = 'canvas'
}

async function removeSelectedStep(): Promise<void> {
  const step = selectedStep.value
  if (!step || !canWrite.value) return
  const accepted = await confirm(
    t('training_core.pipelines.editor.removeNodeTitle'),
    t('training_core.pipelines.editor.removeNodeText', { name: step.name || step.step_key }),
    'warning',
  )
  if (!accepted) return
  draftSteps.value = draftSteps.value
    .filter(item => item.step_id !== step.step_id)
    .map((item, index) => ({ ...item, order_index: index }))
  draftEdges.value = draftEdges.value.filter(edge => edge.from_step_id !== step.step_id && edge.to_step_id !== step.step_id)
  clearServerValidation()
  selectedStepId.value = draftSteps.value[0]?.step_id || ''
  contracts.value = []
}

function openEdgeDialog(): void {
  edgeError.value = ''
  edgeForm.value = { fromStepId: stepOptions.value[0]?.value || '', toStepId: stepOptions.value[1]?.value || '' }
  edgeDialogOpen.value = true
}

function addEdge(): void {
  const { fromStepId, toStepId } = edgeForm.value
  if (!fromStepId || !toStepId || fromStepId === toStepId) {
    edgeError.value = t('training_core.pipelines.editor.edgeInvalid')
    return
  }
  if (draftEdges.value.some(edge => edge.from_step_id === fromStepId && edge.to_step_id === toStepId)) {
    edgeError.value = t('training_core.pipelines.editor.edgeDuplicate')
    return
  }
  draftEdges.value = [...draftEdges.value, {
    edge_id: `local-edge-${Date.now()}`,
    from_step_id: fromStepId,
    to_step_id: toStepId,
  }]
  clearServerValidation()
  edgeDialogOpen.value = false
}

function openConditionalDialogForDraft(): void {
  conditionalError.value = ''
  conditionalForm.value = {
    fromStepId: stepOptions.value[0]?.value || '',
    toStepId: stepOptions.value[1]?.value || '',
    conditionType: 'on_failure',
    conditionExpr: '',
  }
  openConditionalDialog.value = true
}

async function saveContract(): Promise<void> {
  if (!pipeline.value || !selectedStep.value || !canWrite.value) return
  if (selectedStep.value.step_id.startsWith('local-')) {
    actionError.value = t('training_core.pipelines.editor.saveNodeBeforeContract')
    openContractDialog.value = false
    return
  }
  savingContract.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.pipelines.setContract(pipeline.value?.pipeline_id || '', selectedStep.value?.step_id || ''), {
      contract_type: contractForm.value.contract_type,
      name: contractForm.value.name.trim(),
      artifact_uri_pattern: contractForm.value.artifact_uri_pattern.trim(),
      required: contractForm.value.required,
    }))
    showSuccess(t('training_core.pipelines.contractSaved'))
    contractForm.value = { contract_type: 'output', name: '', artifact_uri_pattern: '', required: true }
    openContractDialog.value = false
    await loadContracts(selectedStep.value.step_id)
  } catch {
    // apiCall 已通过宿主通知真实失败；保留 Dialog 状态以便用户重试。
  } finally {
    savingContract.value = false
  }
}

async function saveConditional(): Promise<void> {
  if (!pipeline.value || !canWrite.value) return
  const { fromStepId, toStepId } = conditionalForm.value
  if (!fromStepId || !toStepId || fromStepId === toStepId) {
    conditionalError.value = t('training_core.pipelines.editor.conditionalInvalid')
    return
  }
  if (fromStepId.startsWith('local-') || toStepId.startsWith('local-')) {
    conditionalError.value = t('training_core.pipelines.editor.saveNodeBeforeConditional')
    return
  }
  savingConditional.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.pipelines.setConditional(pipeline.value?.pipeline_id || ''), {
      from_step_id: fromStepId,
      to_step_id: toStepId,
      condition_type: conditionalForm.value.conditionType,
      condition_expr: conditionalForm.value.conditionExpr.trim(),
      priority: 0,
    }))
    showSuccess(t('training_core.pipelines.conditionalSaved'))
    openConditionalDialog.value = false
    await loadConditionals(pipeline.value.pipeline_id)
  } catch {
    // apiCall 已通过宿主通知真实失败；保留错误面板。
  } finally {
    savingConditional.value = false
  }
}

function buildUpdatePayload(): PipelineDraftPayload {
  const keyById = new Map(draftSteps.value.map(step => [step.step_id, step.step_key]))
  return {
    name: draftName.value.trim(),
    description: draftDescription.value,
    steps: draftSteps.value
      .slice()
      .sort((a, b) => a.order_index - b.order_index)
      .map((step, index) => ({
        name: step.name.trim() || step.step_key,
        step_key: step.step_key.trim(),
        description: step.description,
        job_spec_json: { ...step.job_spec_json },
        retry_limit: Math.max(0, Math.min(10, Math.trunc(step.retry_limit))),
        order_index: index,
      })),
    edges: draftEdges.value.flatMap(edge => {
      const from = keyById.get(edge.from_step_id)
      const to = keyById.get(edge.to_step_id)
      return from && to ? [{ from_step_key: from, to_step_key: to }] : []
    }),
  }
}

async function savePipeline(): Promise<void> {
  if (!pipeline.value || !canWrite.value || validating.value || saving.value) return
  validating.value = true
  try {
    if (validationErrors.value.length) {
      actionError.value = t('training_core.pipelines.editor.saveBlockedByValidation')
      mobileTab.value = 'validation'
      return
    }
    const serverResult = await requestServerValidation()
    if (serverResult === null) return
    if (!serverResult || validationErrors.value.length) {
      actionError.value = t('training_core.pipelines.editor.saveBlockedByValidation')
      mobileTab.value = 'validation'
      return
    }
    saving.value = true
    await apiCall(client => client.post(trainingEndpoints.pipelines.update(pipeline.value?.pipeline_id || ''), buildUpdatePayload()))
    showSuccess(t('training_core.pipelines.editor.saveSuccess'))
    await loadPipeline()
  } catch {
    actionError.value = t('training_core.pipelines.editor.saveFailed')
  } finally {
    saving.value = false
    validating.value = false
  }
}

async function triggerRun(): Promise<void> {
  if (!pipeline.value || !canRun.value || !draftReadyToRun.value || isDirty.value || validationErrors.value.length) return
  running.value = true
  try {
    const response = await apiCall<unknown>(client => client.post(trainingEndpoints.pipelines.run(pipeline.value?.pipeline_id || ''), {}))
    if (response === null) throw new Error('pipeline-run-trigger-failed')
    const trigger = parsePipelineRunTrigger(response)
    showSuccess(t('training_core.pipelines.runTriggered'))
    await router.push(`/plugins/training-core/pipeline-runs/${trigger.run_id}`)
  } catch {
    actionError.value = t('training_core.pipelines.runFailed')
  } finally {
    running.value = false
  }
}

async function requestServerValidation(): Promise<boolean | null> {
  actionError.value = ''
  const result = await draftValidation.validate()
  if (draftValidation.failed.value) {
    actionError.value = t('training_core.pipelines.editor.validationRequestFailed')
  }
  return result?.is_valid ?? null
}

function clearServerValidation(): void {
  draftValidation.clear()
}

async function validateDraft(): Promise<void> {
  if (!pipeline.value || validating.value || saving.value) return
  validating.value = true
  mobileTab.value = 'validation'
  try {
    await requestServerValidation()
  } finally {
    validating.value = false
  }
}

const { goBack: navigateBack } = useTrainingPageBack({
  fallback: () => pipeline.value?.project_id
    ? `/plugins/training-core/projects/${pipeline.value.project_id}/pipelines`
    : '/plugins/training-core/projects',
  excludeBackPatterns: () => ['/plugins/training-core/pipeline-runs'],
})

function goBack(): void {
  void navigateBack()
}

onMounted(() => {
  void loadPipeline()
})
</script>

<style scoped>
.training-pipeline-editor {
  min-width: 0;
}

.training-pipeline-editor__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
  margin-bottom: 18px;
}

.training-pipeline-editor__heading,
.training-pipeline-editor__title-line,
.training-pipeline-editor__actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.training-pipeline-editor__heading {
  min-width: 0;
  align-items: flex-start;
}

.training-pipeline-editor__heading-copy {
  min-width: 0;
}

.training-pipeline-editor__breadcrumb {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-bottom: 5px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.72rem;
}

.training-pipeline-editor__title-line {
  flex-wrap: wrap;
}

.training-pipeline-editor__title-line h1 {
  max-width: min(680px, 100%);
  margin: 0;
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  font-size: clamp(1.3rem, 2vw, 1.8rem);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-pipeline-editor__version,
.training-pipeline-editor__saved {
  color: rgb(var(--v-theme-on-surface-variant));
}

.training-pipeline-editor__heading-copy > p {
  margin: 5px 0 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.78rem;
}

.training-pipeline-editor__actions {
  flex-wrap: wrap;
  justify-content: flex-end;
}

.training-pipeline-editor__actions :deep(.v-btn),
.training-pipeline-editor__dialog :deep(.v-btn),
.training-pipeline-editor__mobile-tabs :deep(.v-tab) {
  text-transform: none;
}

.training-pipeline-editor__workspace {
  display: grid;
  grid-template-columns: 172px minmax(0, 1fr) 304px;
  align-items: start;
  gap: 10px;
}

.training-pipeline-editor__canvas-region,
.training-pipeline-editor__config-region,
.training-pipeline-editor__library-region {
  min-width: 0;
}

.training-pipeline-editor__config-region {
  position: sticky;
  top: 16px;
}

.training-pipeline-editor__no-selection {
  display: grid;
  min-height: 300px;
  place-content: center;
  justify-items: center;
  gap: 10px;
  padding: 24px;
  color: rgb(var(--v-theme-on-surface-variant));
  text-align: center;
  background: rgb(var(--v-theme-surface));
  border: 1px dashed rgba(var(--v-theme-on-surface), 0.22);
  border-radius: 12px;
}

.training-pipeline-editor__no-selection strong {
  color: rgb(var(--v-theme-on-surface));
}

.training-pipeline-editor__validation-region {
  margin-top: 14px;
}

.training-pipeline-editor__mobile-tabs {
  display: none;
}

.training-pipeline-editor__loading,
.training-pipeline-editor__state {
  display: grid;
  min-height: 420px;
  place-content: center;
  justify-items: center;
  gap: 12px;
  color: rgb(var(--v-theme-on-surface-variant));
  text-align: center;
}

.training-pipeline-editor__state h1 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 1.25rem;
}

.training-pipeline-editor__state p {
  margin: 0;
}

.training-pipeline-editor__dialog :deep(.v-card) {
  background: rgb(var(--v-theme-surface));
}

@media (max-width: 1199px) {
  .training-pipeline-editor__workspace {
    grid-template-columns: 172px minmax(0, 1fr) minmax(300px, 0.95fr);
  }

  .training-pipeline-editor__config-region {
    position: static;
  }
}

@media (max-width: 980px) and (min-width: 601px) {
  .training-pipeline-editor__workspace {
    grid-template-columns: 168px minmax(0, 1fr);
  }

  .training-pipeline-editor__config-region {
    grid-column: 1 / -1;
  }
}

@media (max-width: 600px) {
  .training-pipeline-editor__header {
    flex-direction: column;
    gap: 12px;
  }

  .training-pipeline-editor__heading {
    width: 100%;
  }

  .training-pipeline-editor__breadcrumb,
  .training-pipeline-editor__heading-copy > p {
    display: none;
  }

  .training-pipeline-editor__title-line h1 {
    max-width: 220px;
    font-size: 1.25rem;
  }

  .training-pipeline-editor__actions {
    width: 100%;
    justify-content: flex-start;
  }

  .training-pipeline-editor__mobile-tabs {
    display: flex;
    margin-bottom: 12px;
  }

  .training-pipeline-editor__workspace {
    display: block;
  }

  .training-pipeline-editor__library-region {
    display: none;
    margin-bottom: 12px;
  }

  .training-pipeline-editor__canvas-region,
  .training-pipeline-editor__config-region,
  .training-pipeline-editor__validation-region {
    display: block;
  }

  .training-pipeline-editor--mobile-tab-nodes .training-pipeline-editor__library-region {
    display: block;
  }

  .training-pipeline-editor--mobile-tab-nodes .training-pipeline-editor__canvas-region,
  .training-pipeline-editor--mobile-tab-validation .training-pipeline-editor__canvas-region,
  .training-pipeline-editor--mobile-tab-validation .training-pipeline-editor__config-region {
    display: none;
  }

  .training-pipeline-editor--mobile-tab-canvas .training-pipeline-editor__library-region,
  .training-pipeline-editor--mobile-tab-validation .training-pipeline-editor__library-region {
    display: none;
  }

  .training-pipeline-editor__config-region {
    margin-top: 12px;
  }

  .training-pipeline-editor--mobile-tab-validation .training-pipeline-editor__validation-region {
    display: block;
  }
}
</style>
