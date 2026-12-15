<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type {
  EditableTensorSpec,
  ModelAlias,
  ModelCard,
  ModelSignature,
  ModelVersion,
  ModelVersionContext,
  PromotionRequest,
  RegisteredModel,
  TensorSpec,
} from '../types/modelRegistry.ts'

interface EditorKeyValue {
  key: string
  value: string
  readonly: boolean
}

const props = defineProps<{
  model: RegisteredModel
  versions: ModelVersion[]
  aliases: ModelAlias[]
  promotionRequests: PromotionRequest[]
  selectedVersion: ModelVersion | null
  signature: ModelSignature | null
  card: ModelCard | null
  loadingVersions: boolean
  loadingVersionDetail: boolean
  savingSignature: boolean
  savingCard: boolean
  canWrite: boolean
  canAdmin: boolean
}>()

const emit = defineEmits<{
  close: []
  deleteModel: [model: RegisteredModel]
  createVersion: []
  loadAliases: []
  selectVersion: [version: ModelVersion]
  transitionStage: [version: ModelVersion, stage: string]
  downloadVersion: [version: ModelVersion]
  deleteAlias: [alias: ModelAlias]
  editAlias: [alias?: ModelAlias]
  saveSignature: [payload: {
    inputs: TensorSpec[]
    outputs: TensorSpec[]
    params: Record<string, unknown>
  }]
  saveCard: [payload: {
    body_md: string
    risks: Array<Record<string, unknown>>
    intended_use: Record<string, unknown>
    limitations: Array<Record<string, unknown>>
  }]
}>()

const { t } = useTrainingI18n()
const stageOrder = ['none', 'dev', 'staging', 'prod', 'archived']
const dtypeOptions = [
  'any', 'float32', 'float16', 'bfloat16', 'int32', 'int64', 'uint8', 'bool', 'string',
]

const signatureInputs = ref<EditableTensorSpec[]>([])
const signatureOutputs = ref<EditableTensorSpec[]>([])
const signatureParams = ref<EditorKeyValue[]>([])
const complexParams = shallowRef<Record<string, unknown>>({})
const modelCardBody = shallowRef('')
const modelCardRisks = ref<EditorKeyValue[]>([])
const modelCardIntendedUse = ref<EditorKeyValue[]>([])
const modelCardLimitations = ref<EditorKeyValue[]>([])
const complexIntendedUse = shallowRef<Record<string, unknown>>({})
const signatureError = shallowRef('')
const cardError = shallowRef('')

const currentStage = computed(() => props.selectedVersion?.stage || props.versions[0]?.stage || 'none')
// The detail panel is driven by the version selected in the history list. Using
// the newest version unconditionally makes the header disagree with the
// selected version after a deep link or when an older version is inspected.
const currentVersion = computed(() => props.selectedVersion || props.versions[0] || null)
const lifecycleStages = computed(() => currentStage.value === 'dev'
  ? ['none', 'dev', 'staging', 'prod', 'archived']
  : ['none', 'staging', 'prod', 'archived'])
const hasExampleArtifact = computed(() => Boolean(props.signature?.examples_artifact_id))
const versionContext = computed<ModelVersionContext | null>(() => props.selectedVersion?.context || null)
const sourceContext = computed(() => versionContext.value?.source || null)
const artifactContext = computed(() => versionContext.value?.artifact || null)
const evaluations = computed(() => versionContext.value?.evaluations || [])
const metricCards = computed(() => {
  const evaluation = evaluations.value.find(item => item.status === 'completed') || evaluations.value[0]
  if (!evaluation) return []
  return Object.entries(evaluation.metrics)
    .filter(([, value]) => typeof value === 'number' || typeof value === 'string')
    .slice(0, 4)
    .map(([name, value]) => ({ name, value: String(value) }))
})
const artifactDisplayName = computed(() => artifactContext.value?.name || '')
const environmentDisplay = computed(() => {
  const environment = sourceContext.value?.environment
  if (!environment) return ''
  return `${environment.name} v${environment.version}`
})
const sourceRunDisplay = computed(() => {
  const name = sourceContext.value?.run?.name?.trim()
  return name ? (name.split('·')[0]?.trim() || name) : ''
})
const sourceJobDisplay = computed(() => {
  const job = sourceContext.value?.job
  // The detail view should identify the source task with its user-facing
  // experiment name.  The entrypoint is an implementation command and can
  // wrap every token in the narrow provenance card; keep it only as a last
  // resort when the experiment has no display name.
  return job?.experiment_name?.trim() || job?.entrypoint?.trim() || ''
})
const sourceExecutionDisplay = computed(() => sourceRunDisplay.value || sourceJobDisplay.value)
const sourceExecutionLabel = computed(() => sourceRunDisplay.value
  ? t('training_core.modelRegistry.sourceRun')
  : t('training_core.modelRegistry.sourceJob'))
const sourceExecutionMobileLabel = computed(() => sourceRunDisplay.value
  ? t('training_core.modelRegistry.sourceRunMobile')
  : t('training_core.modelRegistry.sourceJobMobile'))
const datasetDisplay = computed(() => {
  const dataset = sourceContext.value?.dataset
  return dataset ? `${dataset.name} · ${dataset.version}` : ''
})

interface ProvenanceRow {
  key: 'run' | 'job' | 'dataset' | 'environment' | 'code'
  icon: string
  label: string
  mobileLabel: string
  value: string
  href?: string
}

const provenanceRows = computed<ProvenanceRow[]>(() => {
  const source = sourceContext.value
  return [
    {
      key: 'run',
      icon: 'mdi-source-branch',
      label: sourceExecutionLabel.value,
      mobileLabel: sourceExecutionMobileLabel.value,
      value: sourceExecutionDisplay.value || t('training_core.modelRegistry.sourceNotBound'),
      href: source?.run?.id
        ? `/plugins/training-core/runs/${source.run.id}`
        : source?.job?.id ? `/plugins/training-core/jobs/${source.job.id}` : undefined,
    },
    {
      key: 'dataset',
      icon: 'mdi-database-outline',
      label: t('training_core.modelRegistry.sourceDataset'),
      mobileLabel: t('training_core.modelRegistry.sourceDataset'),
      value: datasetDisplay.value || t('training_core.modelRegistry.sourceNotBound'),
    },
    {
      key: 'environment',
      icon: 'mdi-flask-outline',
      label: t('training_core.modelRegistry.sourceEnvironment'),
      mobileLabel: t('training_core.modelRegistry.sourceEnvironmentMobile'),
      value: environmentDisplay.value || t('training_core.modelRegistry.sourceNotBound'),
    },
  ]
})

const hasLineage = computed(() => Object.keys(props.selectedVersion?.lineage || {}).length > 0)
const hasArtifact = computed(() => Boolean(artifactContext.value))
const modelCardSummary = computed(() => modelCardBody.value.trim())
const relevantPromotionRequests = computed(() => props.promotionRequests.filter(request => (
  request.registered_model_id === props.model.id
  || Boolean(props.selectedVersion && request.version_id === props.selectedVersion.id)
)))

watch(() => props.signature, signature => hydrateSignature(signature), { immediate: true })
watch(() => props.card, card => hydrateCard(card), { immediate: true })

function stageLabel(stage: string): string {
  const knownStages = new Set(['none', 'dev', 'staging', 'prod', 'archived'])
  return knownStages.has(stage)
    ? t(`training_core.modelRegistry.stageOptions.${stage}`, stage)
    : t('training_core.modelRegistry.stageOptions.unknown', '未知阶段')
}

function stageCaption(stage: string): string {
  const knownStages = new Set(['none', 'dev', 'staging', 'prod', 'archived'])
  return knownStages.has(stage)
    ? t(`training_core.modelRegistry.stageDescriptions.${stage}`, stage)
    : t('training_core.modelRegistry.stageOptions.unknown', '未知阶段')
}

function statusLabel(status: string): string {
  const knownStatuses = new Set(['draft', 'pending_review', 'approved', 'rejected', 'archived'])
  return knownStatuses.has(status)
    ? t(`training_core.modelRegistry.statusOptions.${status}`, status)
    : t('training_core.modelRegistry.statusOptions.unknown', '未知状态')
}

function promotionStateLabel(state: string): string {
  const knownStates = new Set(['pending', 'approved', 'rejected', 'expired', 'unavailable'])
  return knownStates.has(state)
    ? t(`training_core.modelRegistry.promotionStates.${state}`, state)
    : t('training_core.modelRegistry.promotionStates.unknown')
}

function visibilityLabel(visibility: RegisteredModel['visibility']): string {
  const knownVisibility = new Set(['private', 'project', 'public'])
  return knownVisibility.has(visibility)
    ? t(`training_core.modelRegistry.visibilityOptions.${visibility}`, visibility)
    : t('training_core.modelRegistry.visibilityOptions.unknown', '未知可见范围')
}

function ownerLabel(): string {
  // Keep internal user identifiers out of the model registry surface.
  return props.model.owner_display_name?.trim() || t('training_core.common.unset')
}

function stageColor(stage: string): string {
  if (stage === 'prod') return 'success'
  if (stage === 'staging') return 'info'
  if (stage === 'dev') return 'warning'
  if (stage === 'archived') return 'secondary'
  return 'default'
}

function statusColor(status: string): string {
  if (status === 'approved') return 'success'
  if (status === 'pending_review') return 'warning'
  if (status === 'rejected') return 'error'
  if (status === 'archived') return 'secondary'
  return 'default'
}

function formatTime(value?: string | null): string {
  if (!value) return t('training_core.common.unset')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? t('training_core.common.unset') : date.toLocaleString()
}

function formatVersionDate(value?: string | null): string {
  if (!value) return t('training_core.common.unset')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? t('training_core.common.unset') : date.toISOString().slice(0, 10)
}

function formatDate(value?: string | null): string {
  return formatVersionDate(value)
}

function getVersionNumber(versionId: string): string {
  const version = props.versions.find(item => item.id === versionId)
  return version ? `v${version.version}` : t('training_core.modelRegistry.versionUnavailable')
}

function hydrateTensorSpecs(specs: TensorSpec[] | undefined): EditableTensorSpec[] {
  return (specs || []).map(spec => ({
    name: spec.name || '',
    dtype: spec.dtype || 'any',
    shape: spec.shape,
    shapeText: (spec.shape || []).map(dim => dim === null ? '*' : String(dim)).join(', '),
    description: spec.description || '',
  }))
}

function hydrateSignature(signature: ModelSignature | null): void {
  signatureInputs.value = hydrateTensorSpecs(signature?.inputs)
  signatureOutputs.value = hydrateTensorSpecs(signature?.outputs)
  const params = signature?.params || {}
  const simpleParams: EditorKeyValue[] = []
  const nestedParams: Record<string, unknown> = {}
  Object.entries(params).forEach(([key, value]) => {
    if (typeof value === 'object' && value !== null) {
      nestedParams[key] = value
      simpleParams.push({ key, value: t('training_core.modelRegistry.structuredValue'), readonly: true })
    } else {
      simpleParams.push({ key, value: String(value), readonly: false })
    }
  })
  signatureParams.value = simpleParams
  complexParams.value = nestedParams
  signatureError.value = ''
}

function cardEntryValue(value: unknown): string {
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value)
  return t('training_core.modelRegistry.structuredValue')
}

function hydrateCard(card: ModelCard | null): void {
  modelCardBody.value = card?.body_md || ''
  modelCardRisks.value = (card?.risks || []).map(item => ({
    key: 'description',
    value: typeof item.description === 'string' ? item.description : t('training_core.modelRegistry.structuredValue'),
    readonly: Object.keys(item).some(key => key !== 'description'),
  }))
  const intendedUse = card?.intended_use || {}
  const simpleIntendedUse: EditorKeyValue[] = []
  const nestedIntendedUse: Record<string, unknown> = {}
  Object.entries(intendedUse).forEach(([key, value]) => {
    if (typeof value === 'object' && value !== null) {
      nestedIntendedUse[key] = value
      simpleIntendedUse.push({ key, value: t('training_core.modelRegistry.structuredValue'), readonly: true })
    } else {
      simpleIntendedUse.push({ key, value: cardEntryValue(value), readonly: false })
    }
  })
  modelCardIntendedUse.value = simpleIntendedUse
  complexIntendedUse.value = nestedIntendedUse
  modelCardLimitations.value = (card?.limitations || []).map(item => ({
    key: 'description',
    value: typeof item.description === 'string' ? item.description : t('training_core.modelRegistry.structuredValue'),
    readonly: Object.keys(item).some(key => key !== 'description'),
  }))
  cardError.value = ''
}

function addTensorSpec(target: 'inputs' | 'outputs'): void {
  const targetList = target === 'inputs' ? signatureInputs : signatureOutputs
  targetList.value.push({ name: '', dtype: 'any', shapeText: '', description: '' })
}

function removeTensorSpec(target: 'inputs' | 'outputs', index: number): void {
  const targetList = target === 'inputs' ? signatureInputs : signatureOutputs
  targetList.value.splice(index, 1)
}

function addParam(): void {
  signatureParams.value.push({ key: '', value: '', readonly: false })
}

function removeParam(index: number): void {
  signatureParams.value.splice(index, 1)
}

function addCardEntry(target: 'risks' | 'intendedUse' | 'limitations'): void {
  const targetList = target === 'risks'
    ? modelCardRisks
    : target === 'intendedUse' ? modelCardIntendedUse : modelCardLimitations
  targetList.value.push({ key: target === 'intendedUse' ? '' : 'description', value: '', readonly: false })
}

function removeCardEntry(target: 'risks' | 'intendedUse' | 'limitations', index: number): void {
  const targetList = target === 'risks'
    ? modelCardRisks
    : target === 'intendedUse' ? modelCardIntendedUse : modelCardLimitations
  targetList.value.splice(index, 1)
}

function parseShape(shapeText: string): Array<number | null> | undefined {
  const text = shapeText.trim()
  if (!text) return undefined
  return text.split(',').map(part => {
    const value = part.trim()
    if (!value || value === '*' || value === '?') return null
    const dimension = Number(value)
    if (!Number.isInteger(dimension) || dimension < 0) throw new Error(t('training_core.modelRegistry.invalidShape'))
    return dimension
  })
}

function serializeTensorSpecs(specs: EditableTensorSpec[], kind: string): TensorSpec[] {
  return specs.map(spec => {
    if (!spec.name.trim()) throw new Error(t('training_core.modelRegistry.fieldNameRequired', { kind }))
    return {
      name: spec.name.trim(),
      dtype: spec.dtype || 'any',
      shape: parseShape(spec.shapeText),
      description: spec.description?.trim() || undefined,
    }
  })
}

function saveSignatureForm(): void {
  signatureError.value = ''
  try {
    const params: Record<string, unknown> = { ...complexParams.value }
    signatureParams.value.forEach(row => {
      if (row.readonly) return
      const key = row.key.trim()
      if (!key) throw new Error(t('training_core.modelRegistry.paramNameRequired'))
      params[key] = row.value
    })
    emit('saveSignature', {
      inputs: serializeTensorSpecs(signatureInputs.value, t('training_core.modelRegistry.input')),
      outputs: serializeTensorSpecs(signatureOutputs.value, t('training_core.modelRegistry.output')),
      params,
    })
  } catch (error: unknown) {
    signatureError.value = error instanceof Error
      ? error.message
      : t('training_core.modelRegistry.signatureInvalid')
  }
}

function cardEntriesToObjects(entries: EditorKeyValue[]): Array<Record<string, unknown>> {
  return entries.filter(entry => entry.value.trim()).map(entry => ({
    [entry.key.trim() || 'description']: entry.value.trim(),
  }))
}

function saveCardForm(): void {
  cardError.value = ''
  try {
    const intendedUse: Record<string, unknown> = { ...complexIntendedUse.value }
    modelCardIntendedUse.value.forEach(row => {
      if (row.readonly) return
      const key = row.key.trim()
      if (!key) throw new Error(t('training_core.modelRegistry.intendedUseNameRequired'))
      intendedUse[key] = row.value.trim()
    })
    emit('saveCard', {
      body_md: modelCardBody.value,
      risks: cardEntriesToObjects(modelCardRisks.value),
      intended_use: intendedUse,
      limitations: cardEntriesToObjects(modelCardLimitations.value),
    })
  } catch (error: unknown) {
    cardError.value = error instanceof Error ? error.message : t('training_core.modelRegistry.cardInvalid')
  }
}
</script>

<template>
  <div class="model-registry-detail-panel">
    <div class="model-registry-detail-panel__header d-flex align-start ga-3">
      <v-avatar class="model-registry-detail-panel__model-icon" color="primary" variant="tonal" size="42">
        <v-icon icon="mdi-cube-outline" />
      </v-avatar>
      <div class="min-width-0 flex-grow-1">
        <div class="model-registry-detail-panel__header-title-row d-flex align-center flex-wrap ga-2">
          <h2 class="text-h6 text-truncate">{{ model.name }}<span v-if="currentVersion" class="model-registry-detail-panel__mobile-version">&nbsp;v{{ currentVersion.version }}</span></h2>
          <v-chip class="model-registry-detail-panel__active-chip" size="small" :color="model.archived ? 'warning' : 'success'" variant="tonal">
            {{ model.archived ? t('training_core.modelRegistry.archived') : t('training_core.modelRegistry.active') }}
          </v-chip>
          <v-chip v-if="currentVersion" class="model-registry-detail-panel__version-chip model-registry-detail-panel__version-chip--desktop" size="small" :color="stageColor(currentVersion.stage)" variant="outlined">
            <span class="model-registry-detail-panel__version-chip-wide">v{{ currentVersion.version }} · {{ stageLabel(currentVersion.stage) }}</span>
            <span class="model-registry-detail-panel__version-chip-mobile">{{ stageLabel(currentVersion.stage) }}</span>
          </v-chip>
        </div>
        <div v-if="model.description" class="model-registry-detail-panel__header-description text-body-2 text-medium-emphasis mt-1">
          {{ model.description }}
        </div>
        <div class="model-registry-detail-panel__header-meta text-caption text-medium-emphasis mt-1">
          <v-chip v-if="currentVersion" class="model-registry-detail-panel__version-chip model-registry-detail-panel__version-chip--mobile" size="small" :color="stageColor(currentVersion.stage)" variant="outlined">
            {{ stageLabel(currentVersion.stage) }}
          </v-chip>
          <span class="model-registry-detail-panel__header-meta-desktop">{{ visibilityLabel(model.visibility) }}</span>
          <span class="model-registry-detail-panel__header-meta-mobile">{{ t('training_core.modelRegistry.registeredOn') }} {{ formatDate(model.created_at) }}</span>
        </div>
      </div>
      <div class="model-registry-detail-panel__header-side-meta text-caption text-medium-emphasis">
        <div class="model-registry-detail-panel__header-owner-meta">{{ t('training_core.modelRegistry.owner') }}：{{ ownerLabel() }}</div>
        <div class="model-registry-detail-panel__header-updated-meta">{{ t('training_core.modelRegistry.updatedAt') }} {{ formatTime(model.updated_at) }}</div>
      </div>
      <div v-if="canAdmin" class="model-registry-detail-panel__admin-menu">
        <v-menu location="bottom end">
          <template #activator="{ props: menuProps }">
            <v-btn
              v-bind="menuProps"
              icon="mdi-dots-vertical"
              variant="text"
              :aria-label="t('training_core.common.actions.actions')"
              :title="t('training_core.common.actions.actions')"
            />
          </template>
          <v-list density="compact">
            <v-list-item
              :title="t('training_core.modelRegistry.actions.delete')"
              prepend-icon="mdi-delete-outline"
              @click="emit('deleteModel', model)"
            />
          </v-list>
        </v-menu>
      </div>
      <v-btn
        class="model-registry-detail-panel__close model-registry-detail-panel__close--desktop"
        icon="mdi-close"
        variant="text"
        :aria-label="t('training_core.modelRegistry.actions.close')"
        :title="t('training_core.modelRegistry.actions.close')"
        @click="emit('close')"
      />
      <v-btn
        class="model-registry-detail-panel__close model-registry-detail-panel__close--mobile"
        icon="mdi-chevron-up"
        variant="text"
        :aria-label="t('training_core.modelRegistry.actions.collapse')"
        :title="t('training_core.modelRegistry.actions.collapse')"
        @click="emit('close')"
      />
    </div>

    <div class="model-registry-detail-panel__mobile-body">
    <v-divider />

    <div class="model-registry-detail-panel__lifecycle mt-4">
      <div class="text-subtitle-2 mb-3">{{ t('training_core.modelRegistry.lifecycle') }}</div>
      <div class="model-registry-detail-panel__rail">
        <div
          v-for="stage in lifecycleStages"
          :key="stage"
          class="model-registry-detail-panel__rail-step"
          :class="{ 'model-registry-detail-panel__rail-step--active': stage === currentStage }"
        >
          <v-avatar size="34" :color="stage === currentStage ? 'primary' : undefined" :variant="stage === currentStage ? 'flat' : 'outlined'">
            <v-icon :icon="stage === 'none' ? 'mdi-pencil-outline' : stage === 'dev' ? 'mdi-flask-outline' : stage === 'staging' ? 'mdi-rocket-launch-outline' : stage === 'prod' ? 'mdi-check-circle-outline' : 'mdi-archive-outline'" />
          </v-avatar>
          <span class="text-caption text-center mt-1">{{ stageLabel(stage) }}</span>
          <span class="model-registry-detail-panel__stage-caption">{{ stageCaption(stage) }}</span>
        </div>
      </div>
    </div>

    <div class="model-registry-detail-panel__desktop-version-heading d-flex align-center mt-5 mb-2">
      <h3 class="text-subtitle-1">
        <span class="model-registry-detail-panel__versions-wide">{{ t('training_core.modelRegistry.versions') }}</span>
        <span class="model-registry-detail-panel__versions-mobile">{{ t('training_core.modelRegistry.version') }}</span>
      </h3>
      <v-spacer />
      <v-btn
        v-if="canWrite && !model.archived"
        size="small"
        variant="tonal"
        prepend-icon="mdi-plus"
        :aria-label="t('training_core.modelRegistry.addVersion')"
        :title="t('training_core.modelRegistry.addVersion')"
        @click="emit('createVersion')"
      >
        {{ t('training_core.modelRegistry.addVersion') }}
      </v-btn>
    </div>

    <v-progress-linear v-if="loadingVersions" indeterminate color="primary" class="mb-2" />
    <v-alert v-if="!loadingVersions && !versions.length" type="info" variant="tonal" density="compact">
      {{ t('training_core.modelRegistry.noVersions') }}
    </v-alert>

    <div v-if="versions.length" class="model-registry-detail-panel__version-overview">
      <section class="model-registry-detail-panel__version-history">
        <div class="text-caption text-medium-emphasis mb-2">{{ t('training_core.modelRegistry.versionHistory') }}</div>
        <div v-for="version in versions" :key="version.id" class="model-registry-detail-panel__version-choice-row">
          <button
            type="button"
            class="model-registry-detail-panel__version-choice"
            :class="{ 'model-registry-detail-panel__version-choice--selected': version.id === selectedVersion?.id }"
            @click="emit('selectVersion', version)"
          >
            <span class="font-weight-medium">v{{ version.version }}</span>
            <v-chip size="x-small" :color="stageColor(version.stage)" variant="tonal">{{ stageLabel(version.stage) }}</v-chip>
            <span
              class="model-registry-detail-panel__version-date text-caption text-medium-emphasis"
              :title="formatVersionDate(version.created_at)"
            >{{ formatVersionDate(version.created_at) }}</span>
          </button>
          <v-select
            v-if="canWrite"
            :model-value="version.stage"
            :items="stageOrder.map(value => ({ title: stageLabel(value), value }))"
            density="compact"
            variant="outlined"
            hide-details
            class="model-registry-detail-panel__stage-select"
            :aria-label="t('training_core.modelRegistry.changeStage', { version: version.version })"
            :title="t('training_core.modelRegistry.changeStage', { version: version.version })"
            @click.stop
            @update:model-value="emit('transitionStage', version, $event)"
          />
        </div>
      </section>

      <section v-if="selectedVersion" class="model-registry-detail-panel__version-glance">
        <div class="text-caption text-medium-emphasis mb-2">{{ t('training_core.modelRegistry.versionInformation') }}</div>
        <div class="model-registry-detail-panel__glance-grid">
          <v-card variant="outlined" class="model-registry-detail-panel__glance-card model-registry-detail-panel__glance-card--provenance">
            <v-card-text>
              <div class="text-caption text-medium-emphasis mb-1">{{ t('training_core.modelRegistry.provenance') }}</div>
              <div v-for="row in provenanceRows" :key="`glance-${row.key}`" class="model-registry-detail-panel__glance-provenance-row">
                <span class="text-caption text-medium-emphasis">{{ row.label }}</span>
                <a v-if="row.href && row.value !== t('training_core.modelRegistry.sourceNotBound')" :href="row.href" class="text-body-2 text-primary text-decoration-none">
                  {{ row.value }}
                </a>
                <span v-else class="text-body-2" :class="{ 'text-medium-emphasis': row.value === t('training_core.modelRegistry.sourceNotBound') }">
                  {{ row.value }}
                </span>
              </div>
            </v-card-text>
          </v-card>
          <v-card variant="outlined" class="model-registry-detail-panel__glance-card model-registry-detail-panel__glance-card--metrics">
            <v-card-text>
              <div class="text-caption text-medium-emphasis">{{ t('training_core.modelRegistry.primaryMetrics') }}</div>
              <div v-if="metricCards.length" class="model-registry-detail-panel__glance-metrics mt-2">
                <div v-for="metric in metricCards.slice(0, 2)" :key="metric.name" class="model-registry-detail-panel__glance-metric">
                  <span class="text-caption text-medium-emphasis">{{ metric.name }}</span>
                  <span class="text-body-2">{{ metric.value }}</span>
                </div>
              </div>
              <div v-else class="text-body-2 text-medium-emphasis mt-1">{{ t('training_core.common.unset') }}</div>
            </v-card-text>
          </v-card>
          <v-card variant="outlined" class="model-registry-detail-panel__glance-card model-registry-detail-panel__glance-card--artifact">
            <v-card-text>
              <div class="text-caption text-medium-emphasis">{{ t('training_core.modelRegistry.modelArtifact') }}</div>
              <div v-if="artifactContext" class="model-registry-detail-panel__glance-artifact d-flex align-start ga-1 mt-2">
                <v-icon class="model-registry-detail-panel__glance-artifact-icon text-success" icon="mdi-file-check-outline" size="18" />
                <div class="min-width-0">
                  <div class="text-body-2 model-registry-detail-panel__glance-artifact-name" :title="artifactDisplayName">{{ artifactDisplayName }}</div>
                  <div class="text-caption text-success">{{ t('training_core.modelRegistry.artifactVerified') }}</div>
                </div>
              </div>
              <div v-else class="text-body-2 text-medium-emphasis mt-1">{{ t('training_core.modelRegistry.artifactNotBound') }}</div>
            </v-card-text>
          </v-card>
        </div>
      </section>
    </div>

    <v-card v-if="selectedVersion" variant="outlined" class="mt-4 model-registry-detail-panel__version-detail">
      <v-card-title class="model-registry-detail-panel__version-title d-flex align-center text-subtitle-1">
        {{ t('training_core.modelRegistry.versionPanelTitle', { version: selectedVersion.version }) }}
        <v-spacer />
        <v-btn
          class="model-registry-detail-panel__version-close"
          icon="mdi-close"
          variant="text"
          size="small"
          :aria-label="t('training_core.modelRegistry.actions.closeVersion')"
          :title="t('training_core.modelRegistry.actions.closeVersion')"
          @click="emit('selectVersion', selectedVersion)"
        />
      </v-card-title>
      <v-card-text>
        <div class="model-registry-detail-panel__version-meta d-flex flex-wrap align-center ga-2 mb-3">
          <v-chip size="small" :color="stageColor(selectedVersion.stage)" variant="tonal">{{ stageLabel(selectedVersion.stage) }}</v-chip>
          <v-chip size="small" :color="statusColor(selectedVersion.status)" variant="tonal">{{ statusLabel(selectedVersion.status) }}</v-chip>
          <span class="text-caption text-medium-emphasis">{{ formatTime(selectedVersion.updated_at || selectedVersion.created_at) }}</span>
          <v-chip v-if="hasExampleArtifact" size="small" variant="tonal">{{ t('training_core.modelRegistry.exampleArtifactLinked') }}</v-chip>
        </div>
        <div v-if="selectedVersion.description" class="model-registry-detail-panel__version-description text-body-2 text-medium-emphasis mb-3">{{ selectedVersion.description }}</div>

        <div class="model-registry-detail-panel__facts mt-4">
          <v-card variant="outlined" class="model-registry-detail-panel__desktop-redundant model-registry-detail-panel__fact-card model-registry-detail-panel__provenance-card">
            <v-card-title class="text-subtitle-2">
              <span class="model-registry-detail-panel__provenance-title-wide">{{ t('training_core.modelRegistry.provenance') }}</span>
              <span class="model-registry-detail-panel__provenance-title-mobile">{{ t('training_core.modelRegistry.provenanceMobile') }}</span>
            </v-card-title>
            <v-list density="compact" bg-color="transparent" class="py-0">
              <v-list-item v-for="row in provenanceRows" :key="row.key" class="model-registry-detail-panel__provenance-row px-0">
                <template #prepend>
                  <v-icon :icon="row.icon" size="18" class="me-3 text-medium-emphasis" />
                </template>
                <v-list-item-title class="text-body-2 text-medium-emphasis">
                  <span class="model-registry-detail-panel__provenance-label-wide">{{ row.label }}</span>
                  <span class="model-registry-detail-panel__provenance-label-mobile">{{ row.mobileLabel }}</span>
                </v-list-item-title>
                <template #append>
                  <a v-if="row.href && row.value !== t('training_core.modelRegistry.sourceNotBound')" :href="row.href" class="text-body-2 text-primary text-decoration-none text-truncate model-registry-detail-panel__provenance-value">
                    {{ row.value }}
                  </a>
                  <span v-else class="text-body-2 text-truncate model-registry-detail-panel__provenance-value" :class="{ 'text-medium-emphasis': !sourceContext || row.value === t('training_core.modelRegistry.sourceNotBound') }">
                    {{ row.value }}
                  </span>
                </template>
              </v-list-item>
            </v-list>
            <v-card-text class="model-registry-detail-panel__lineage-note text-caption text-medium-emphasis pt-2">
              {{ hasLineage ? t('training_core.modelRegistry.lineageRecorded') : t('training_core.modelRegistry.lineageNotRecorded') }}
            </v-card-text>
          </v-card>

          <v-card variant="outlined" class="model-registry-detail-panel__desktop-redundant model-registry-detail-panel__fact-card mt-3">
            <v-card-title class="text-subtitle-2">
              <span class="model-registry-detail-panel__artifact-label-wide">{{ t('training_core.modelRegistry.modelArtifact') }}</span>
              <span class="model-registry-detail-panel__artifact-label-mobile">{{ t('training_core.modelRegistry.modelArtifactMobile') }}</span>
            </v-card-title>
            <v-card-text v-if="artifactContext" class="d-flex align-center ga-3">
              <v-avatar size="36" color="success" variant="tonal">
                <v-icon icon="mdi-file-check-outline" />
              </v-avatar>
              <div class="min-width-0 flex-grow-1">
                <div class="text-body-2 text-truncate">{{ artifactDisplayName }}</div>
                <div class="text-caption text-medium-emphasis">
                  {{ t('training_core.modelRegistry.artifactVerified') }} · {{ formatTime(artifactContext.created_at) }}
                </div>
              </div>
              <v-btn
                v-if="selectedVersion.object_key || selectedVersion.source_artifact_id"
                icon="mdi-download-outline"
                variant="text"
                size="small"
                :aria-label="t('training_core.modelRegistry.downloadVersion')"
                :title="t('training_core.modelRegistry.downloadVersion')"
                @click="emit('downloadVersion', selectedVersion)"
              />
            </v-card-text>
            <v-card-text v-else class="text-body-2 text-medium-emphasis">
              {{ hasArtifact ? t('training_core.modelRegistry.artifactReady') : t('training_core.modelRegistry.artifactNotBound') }}
              <div class="text-caption mt-1">{{ t('training_core.modelRegistry.artifactSourceHint') }}</div>
            </v-card-text>
          </v-card>

          <div class="model-registry-detail-panel__evaluation-heading model-registry-detail-panel__desktop-redundant d-flex align-center mt-3 mb-2">
            <div class="text-subtitle-2">
              <span class="model-registry-detail-panel__evaluation-label-wide">{{ t('training_core.modelRegistry.evaluation') }}</span>
              <span class="model-registry-detail-panel__evaluation-label-mobile">{{ t('training_core.modelRegistry.evaluationMobile') }}</span>
            </div>
            <v-spacer />
            <span v-if="evaluations.length" class="text-caption text-medium-emphasis">{{ evaluations[0].evaluator }}</span>
          </div>
          <div v-if="metricCards.length" class="model-registry-detail-panel__desktop-redundant model-registry-detail-panel__metric-grid">
            <v-card v-for="metric in metricCards" :key="metric.name" variant="outlined" class="model-registry-detail-panel__metric-card">
              <v-card-text>
                <div class="text-caption text-medium-emphasis">{{ metric.name }}</div>
                <div class="text-h6 mt-1">{{ metric.value }}</div>
              </v-card-text>
            </v-card>
          </div>
          <v-alert v-else type="info" variant="tonal" density="compact" class="model-registry-detail-panel__desktop-redundant">
            {{ t('training_core.modelRegistry.noEvaluations') }}
          </v-alert>

          <v-card variant="outlined" class="model-registry-detail-panel__desktop-model-card-summary model-registry-detail-panel__fact-card mt-3">
            <v-card-title class="text-subtitle-2">
              <span class="model-registry-detail-panel__model-card-label-wide">{{ t('training_core.modelRegistry.modelCardSummary') }}</span>
              <span class="model-registry-detail-panel__model-card-label-mobile">{{ t('training_core.modelRegistry.modelCardSummaryMobile') }}</span>
            </v-card-title>
            <v-card-text v-if="modelCardSummary" class="text-body-2 model-registry-detail-panel__card-preview">
              {{ modelCardSummary }}
            </v-card-text>
            <v-card-text v-else class="text-body-2 text-medium-emphasis">
              {{ t('training_core.modelRegistry.noModelCard') }}
            </v-card-text>
          </v-card>

          <details class="model-registry-detail-panel__mobile-collapsible mt-3">
            <summary>
              <v-icon icon="mdi-book-open-outline" size="18" />
              <span class="model-registry-detail-panel__model-card-label-wide">{{ t('training_core.modelRegistry.modelCardSummary') }}</span>
              <span class="model-registry-detail-panel__model-card-label-mobile">{{ t('training_core.modelRegistry.modelCardSummaryMobile') }}</span>
              <v-icon icon="mdi-chevron-right" size="20" class="model-registry-detail-panel__collapse-icon" />
            </summary>
            <div class="text-body-2 model-registry-detail-panel__card-preview pt-3">
              {{ modelCardSummary || t('training_core.modelRegistry.noModelCard') }}
            </div>
          </details>

          <section class="model-registry-detail-panel__desktop-audit-section">
            <div class="d-flex align-center mt-3 mb-2">
              <div class="text-subtitle-2">{{ t('training_core.modelRegistry.approvalAudit') }}</div>
            </div>
            <v-alert v-if="!relevantPromotionRequests.length" type="info" variant="tonal" density="compact">
              {{ t('training_core.modelRegistry.noApprovalAudit') }}
            </v-alert>
            <v-table v-else density="compact" class="model-registry-detail-panel__audit">
              <thead>
                <tr>
                  <th>{{ t('training_core.modelRegistry.transition') }}</th>
                  <th>{{ t('training_core.modelRegistry.status') }}</th>
                  <th>{{ t('training_core.modelRegistry.createdAt') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="request in relevantPromotionRequests" :key="request.id">
                  <td>{{ stageLabel(request.from_stage) }} → {{ stageLabel(request.to_stage) }}</td>
                  <td><v-chip size="x-small" variant="tonal">{{ promotionStateLabel(request.state) }}</v-chip></td>
                  <td class="text-medium-emphasis">{{ formatTime(request.created_at) }}</td>
                </tr>
              </tbody>
            </v-table>
          </section>

          <details class="model-registry-detail-panel__mobile-collapsible mt-3">
            <summary>
              <v-icon icon="mdi-shield-check-outline" size="18" />
              <span>{{ t('training_core.modelRegistry.approvalAudit') }}</span>
              <v-icon icon="mdi-chevron-right" size="20" class="model-registry-detail-panel__collapse-icon" />
            </summary>
            <div v-if="!relevantPromotionRequests.length" class="text-body-2 text-medium-emphasis pt-3">
              {{ t('training_core.modelRegistry.noApprovalAudit') }}
            </div>
            <v-table v-else density="compact" class="model-registry-detail-panel__audit mt-3">
              <thead>
                <tr>
                  <th>{{ t('training_core.modelRegistry.transition') }}</th>
                  <th>{{ t('training_core.modelRegistry.status') }}</th>
                  <th>{{ t('training_core.modelRegistry.createdAt') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="request in relevantPromotionRequests" :key="`mobile-${request.id}`">
                  <td>{{ stageLabel(request.from_stage) }} → {{ stageLabel(request.to_stage) }}</td>
                  <td><v-chip size="x-small" variant="tonal">{{ promotionStateLabel(request.state) }}</v-chip></td>
                  <td class="text-medium-emphasis">{{ formatTime(request.created_at) }}</td>
                </tr>
              </tbody>
            </v-table>
          </details>

          <div class="model-registry-detail-panel__actions-heading text-subtitle-2 mt-4 mb-2">
            {{ t('training_core.common.actions.actions') }}
          </div>
          <div class="model-registry-detail-panel__actions d-flex flex-wrap align-center ga-2 mt-0">
            <v-btn
              v-if="canWrite && selectedVersion.stage === 'staging'"
              color="primary"
              variant="flat"
              class="model-registry-detail-panel__primary-action"
              prepend-icon="mdi-rocket-launch-outline"
              @click="emit('transitionStage', selectedVersion, 'prod')"
            >
              <span class="model-registry-detail-panel__action-wide">{{ t('training_core.modelRegistry.promoteToProduction') }}</span>
              <span class="model-registry-detail-panel__action-compact">{{ t('training_core.modelRegistry.promoteCompact') }}</span>
            </v-btn>
            <v-btn
              v-if="canWrite && selectedVersion.stage !== 'none' && selectedVersion.stage !== 'archived'"
              variant="outlined"
              prepend-icon="mdi-undo-variant"
              @click="emit('transitionStage', selectedVersion, 'none')"
            >
              <span class="model-registry-detail-panel__action-wide">{{ t('training_core.modelRegistry.rollbackToDraft') }}</span>
              <span class="model-registry-detail-panel__action-compact">{{ t('training_core.modelRegistry.rollbackCompact') }}</span>
            </v-btn>
            <v-btn
              v-if="selectedVersion.object_key || selectedVersion.source_artifact_id"
              variant="outlined"
              prepend-icon="mdi-download-outline"
              @click="emit('downloadVersion', selectedVersion)"
            >
              <span class="model-registry-detail-panel__action-wide">{{ t('training_core.modelRegistry.downloadVersion') }}</span>
              <span class="model-registry-detail-panel__action-compact">{{ t('training_core.modelRegistry.downloadCompact') }}</span>
            </v-btn>
            <v-btn
              v-if="sourceContext?.job?.id"
              variant="outlined"
              prepend-icon="mdi-open-in-new"
              :href="`/plugins/training-core/jobs/${sourceContext.job.id}`"
            >
              <span class="model-registry-detail-panel__action-wide">{{ t('training_core.modelRegistry.sourceOpen') }}</span>
              <span class="model-registry-detail-panel__action-compact">{{ t('training_core.modelRegistry.sourceOpenCompact') }}</span>
            </v-btn>
          </div>
        </div>

        <v-progress-linear v-if="loadingVersionDetail" indeterminate color="primary" class="mb-3" />
        <v-expansion-panels class="model-registry-detail-panel__advanced-editors" variant="accordion">
          <v-expansion-panel>
            <v-expansion-panel-title>{{ t('training_core.modelRegistry.signature') }}</v-expansion-panel-title>
            <v-expansion-panel-text>
              <v-alert v-if="signatureError" type="error" variant="tonal" density="compact" class="mb-3">{{ signatureError }}</v-alert>
              <div class="text-caption text-medium-emphasis mb-3">{{ t('training_core.modelRegistry.signatureHint') }}</div>
              <div class="text-subtitle-2 mb-2">{{ t('training_core.modelRegistry.inputs') }}</div>
              <div v-for="(spec, index) in signatureInputs" :key="`input-${index}`" class="model-registry-detail-panel__field-row mb-2">
                <v-text-field v-model="spec.name" :label="t('training_core.modelRegistry.fieldName')" density="compact" variant="outlined" hide-details :readonly="!canWrite" />
                <v-select v-model="spec.dtype" :label="t('training_core.modelRegistry.dtype')" :items="dtypeOptions" density="compact" variant="outlined" hide-details :readonly="!canWrite" />
                <v-text-field v-model="spec.shapeText" :label="t('training_core.modelRegistry.shape')" density="compact" variant="outlined" hide-details :readonly="!canWrite" />
                <v-btn v-if="canWrite" icon="mdi-delete-outline" color="error" variant="text" size="small" :aria-label="t('training_core.modelRegistry.actions.removeField')" @click="removeTensorSpec('inputs', index)" />
              </div>
              <v-btn v-if="canWrite" size="small" variant="text" prepend-icon="mdi-plus" @click="addTensorSpec('inputs')">{{ t('training_core.modelRegistry.addField') }}</v-btn>

              <div class="text-subtitle-2 mt-4 mb-2">{{ t('training_core.modelRegistry.outputs') }}</div>
              <div v-for="(spec, index) in signatureOutputs" :key="`output-${index}`" class="model-registry-detail-panel__field-row mb-2">
                <v-text-field v-model="spec.name" :label="t('training_core.modelRegistry.fieldName')" density="compact" variant="outlined" hide-details :readonly="!canWrite" />
                <v-select v-model="spec.dtype" :label="t('training_core.modelRegistry.dtype')" :items="dtypeOptions" density="compact" variant="outlined" hide-details :readonly="!canWrite" />
                <v-text-field v-model="spec.shapeText" :label="t('training_core.modelRegistry.shape')" density="compact" variant="outlined" hide-details :readonly="!canWrite" />
                <v-btn v-if="canWrite" icon="mdi-delete-outline" color="error" variant="text" size="small" :aria-label="t('training_core.modelRegistry.actions.removeField')" @click="removeTensorSpec('outputs', index)" />
              </div>
              <v-btn v-if="canWrite" size="small" variant="text" prepend-icon="mdi-plus" @click="addTensorSpec('outputs')">{{ t('training_core.modelRegistry.addField') }}</v-btn>

              <div class="text-subtitle-2 mt-4 mb-2">{{ t('training_core.modelRegistry.parameters') }}</div>
              <div v-for="(row, index) in signatureParams" :key="`param-${index}`" class="model-registry-detail-panel__field-row mb-2">
                <v-text-field v-model="row.key" :label="t('training_core.modelRegistry.parameterName')" density="compact" variant="outlined" hide-details :readonly="!canWrite || row.readonly" />
                <v-text-field v-model="row.value" :label="t('training_core.modelRegistry.parameterValue')" density="compact" variant="outlined" hide-details :readonly="!canWrite || row.readonly" />
                <v-btn v-if="canWrite && !row.readonly" icon="mdi-delete-outline" color="error" variant="text" size="small" :aria-label="t('training_core.modelRegistry.actions.removeField')" @click="removeParam(index)" />
              </div>
              <v-btn v-if="canWrite" size="small" variant="text" prepend-icon="mdi-plus" @click="addParam">{{ t('training_core.modelRegistry.addParameter') }}</v-btn>
              <div v-if="canWrite" class="mt-3">
                <v-btn size="small" color="primary" variant="tonal" :loading="savingSignature" @click="saveSignatureForm">{{ t('training_core.common.actions.save') }}</v-btn>
              </div>
            </v-expansion-panel-text>
          </v-expansion-panel>
          <v-expansion-panel>
            <v-expansion-panel-title>{{ t('training_core.modelRegistry.modelCard') }}</v-expansion-panel-title>
            <v-expansion-panel-text>
              <v-alert v-if="cardError" type="error" variant="tonal" density="compact" class="mb-3">{{ cardError }}</v-alert>
              <v-textarea v-model="modelCardBody" :label="t('training_core.modelRegistry.modelCardBody')" :readonly="!canWrite" rows="5" variant="outlined" density="compact" class="mb-3" />
              <div class="text-subtitle-2 mb-2">{{ t('training_core.modelRegistry.risks') }}</div>
              <div v-for="(row, index) in modelCardRisks" :key="`risk-${index}`" class="model-registry-detail-panel__field-row mb-2">
                <v-text-field v-model="row.value" :label="t('training_core.modelRegistry.description')" density="compact" variant="outlined" hide-details :readonly="!canWrite || row.readonly" />
                <v-btn v-if="canWrite && !row.readonly" icon="mdi-delete-outline" color="error" variant="text" size="small" :aria-label="t('training_core.modelRegistry.actions.removeField')" @click="removeCardEntry('risks', index)" />
              </div>
              <v-btn v-if="canWrite" size="small" variant="text" prepend-icon="mdi-plus" @click="addCardEntry('risks')">{{ t('training_core.modelRegistry.addEntry') }}</v-btn>

              <div class="text-subtitle-2 mt-4 mb-2">{{ t('training_core.modelRegistry.intendedUse') }}</div>
              <div v-for="(row, index) in modelCardIntendedUse" :key="`use-${index}`" class="model-registry-detail-panel__field-row mb-2">
                <v-text-field v-model="row.key" :label="t('training_core.modelRegistry.parameterName')" density="compact" variant="outlined" hide-details :readonly="!canWrite || row.readonly" />
                <v-text-field v-model="row.value" :label="t('training_core.modelRegistry.parameterValue')" density="compact" variant="outlined" hide-details :readonly="!canWrite || row.readonly" />
                <v-btn v-if="canWrite && !row.readonly" icon="mdi-delete-outline" color="error" variant="text" size="small" :aria-label="t('training_core.modelRegistry.actions.removeField')" @click="removeCardEntry('intendedUse', index)" />
              </div>
              <v-btn v-if="canWrite" size="small" variant="text" prepend-icon="mdi-plus" @click="addCardEntry('intendedUse')">{{ t('training_core.modelRegistry.addEntry') }}</v-btn>

              <div class="text-subtitle-2 mt-4 mb-2">{{ t('training_core.modelRegistry.limitations') }}</div>
              <div v-for="(row, index) in modelCardLimitations" :key="`limitation-${index}`" class="model-registry-detail-panel__field-row mb-2">
                <v-text-field v-model="row.value" :label="t('training_core.modelRegistry.description')" density="compact" variant="outlined" hide-details :readonly="!canWrite || row.readonly" />
                <v-btn v-if="canWrite && !row.readonly" icon="mdi-delete-outline" color="error" variant="text" size="small" :aria-label="t('training_core.modelRegistry.actions.removeField')" @click="removeCardEntry('limitations', index)" />
              </div>
              <v-btn v-if="canWrite" size="small" variant="text" prepend-icon="mdi-plus" @click="addCardEntry('limitations')">{{ t('training_core.modelRegistry.addEntry') }}</v-btn>
              <div v-if="canWrite" class="mt-3">
                <v-btn size="small" color="primary" variant="tonal" :loading="savingCard" @click="saveCardForm">{{ t('training_core.common.actions.save') }}</v-btn>
              </div>
            </v-expansion-panel-text>
          </v-expansion-panel>
        </v-expansion-panels>
      </v-card-text>
    </v-card>
    </div>

    <section class="model-registry-detail-panel__aliases-section">
      <div class="d-flex align-center mt-5 mb-2">
        <h3 class="text-subtitle-1">{{ t('training_core.modelRegistry.aliases') }}</h3>
        <v-spacer />
        <v-btn v-if="canWrite" :disabled="!versions.length" size="small" variant="text" prepend-icon="mdi-plus" @click="emit('editAlias')">{{ t('training_core.modelRegistry.createAlias', '添加别名') }}</v-btn>
        <v-btn size="small" variant="text" prepend-icon="mdi-refresh" @click="emit('loadAliases')">{{ t('training_core.common.actions.refresh') }}</v-btn>
      </div>
      <div v-if="aliases.length" class="d-flex flex-wrap ga-2">
        <v-chip v-for="alias in aliases" :key="alias.id" size="small" variant="tonal">
          {{ alias.alias }} → {{ getVersionNumber(alias.version_id) }}
          <v-btn v-if="canWrite" icon="mdi-pencil" size="x-small" variant="text" :aria-label="t('training_core.modelRegistry.editAlias', '编辑别名')" @click.stop="emit('editAlias', alias)" />
          <v-btn v-if="canAdmin" icon="mdi-close" size="x-small" variant="text" :aria-label="t('training_core.modelRegistry.confirmDeleteAliasTitle')" @click.stop="emit('deleteAlias', alias)" />
        </v-chip>
      </div>
      <div v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.modelRegistry.noAliases') }}</div>
    </section>

    <div v-if="currentVersion?.object_status === 'verified'" class="model-registry-detail-panel__download-availability d-flex align-center ga-2 text-caption text-success mt-4" data-test="model-version-object-verified">
      <v-chip size="x-small" variant="tonal" color="success">{{ t('training_core.jobDetail.artifacts.objectVerified', '对象已验证') }}</v-chip>
      <span>{{ t('training_core.modelRegistry.downloadAvailable') }}</span>
    </div>
    <div v-else-if="currentVersion?.object_status === 'missing'" class="model-registry-detail-panel__download-availability d-flex align-center ga-2 text-caption text-error mt-4" data-test="model-version-object-missing">
      <v-chip size="x-small" variant="tonal" color="error">{{ t('training_core.jobDetail.artifacts.objectMissing', '对象缺失') }}</v-chip>
      <span>{{ t('training_core.jobDetail.messages.artifactMissing', '存储对象缺失，请重新上传或重新生成产物') }}</span>
    </div>
    <div v-else-if="currentVersion?.object_key || currentVersion?.source_artifact_id" class="model-registry-detail-panel__download-availability text-caption text-medium-emphasis mt-4">
      {{ t('training_core.modelRegistry.downloadAvailable') }}
    </div>
  </div>
</template>

<style scoped>
.model-registry-detail-panel {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  min-height: 100%;
  padding: 20px;
}

.model-registry-detail-panel__header h2 {
  margin: 0;
}

.model-registry-detail-panel__header-side-meta {
  flex: 0 0 auto;
  text-align: right;
  white-space: nowrap;
}

.model-registry-detail-panel__model-icon,
.model-registry-detail-panel__mobile-version,
.model-registry-detail-panel__close--mobile,
.model-registry-detail-panel__admin-menu,
.model-registry-detail-panel__stage-caption,
.model-registry-detail-panel__version-chip-mobile,
.model-registry-detail-panel__version-chip--mobile,
.model-registry-detail-panel__header-meta-mobile,
.model-registry-detail-panel__versions-mobile,
.model-registry-detail-panel__action-compact,
.model-registry-detail-panel__provenance-label-mobile,
.model-registry-detail-panel__artifact-label-mobile,
.model-registry-detail-panel__evaluation-label-mobile,
.model-registry-detail-panel__model-card-label-mobile,
.model-registry-detail-panel__provenance-title-mobile {
  display: none;
}

.model-registry-detail-panel__active-chip {
  display: none !important;
}

/* M15 详情现在由弹层承载；桌面必须保留明确的关闭入口。 */
.model-registry-detail-panel__close--desktop {
  display: none !important;
}

.model-registry-detail-panel__description {
  border-left: 3px solid rgb(var(--v-theme-primary));
  padding: 12px 14px;
  margin-top: 16px;
  background: rgba(var(--v-theme-primary), .05);
  border-radius: 0 8px 8px 0;
}

.model-registry-detail-panel__facts-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
  gap: 12px;
}

.model-registry-detail-panel__provenance-row {
  min-height: 40px;
  border-bottom: 1px solid rgba(var(--v-border-color), .12);
}

.model-registry-detail-panel__provenance-row:last-child {
  border-bottom: 0;
}

.model-registry-detail-panel__provenance-row :deep(.v-list-item__content),
.model-registry-detail-panel__provenance-row :deep(.v-list-item__append) {
  min-width: 0;
  overflow: hidden;
}

.model-registry-detail-panel__provenance-value {
  max-width: 58%;
  text-align: right;
}

.model-registry-detail-panel__metric-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.model-registry-detail-panel__metric-card {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-detail-panel__metric-card .v-card-text {
  padding: 12px 14px;
}

.model-registry-detail-panel__version-overview {
  display: grid;
  grid-template-columns: minmax(118px, .55fr) minmax(0, 1.45fr);
  gap: 12px;
  align-items: start;
}

.model-registry-detail-panel__version-choice-row {
  min-width: 0;
}

.model-registry-detail-panel__version-history,
.model-registry-detail-panel__version-glance {
  min-width: 0;
}

.model-registry-detail-panel__version-choice {
  width: 100%;
  min-height: 48px;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  grid-template-rows: auto auto;
  gap: 6px;
  align-items: center;
  border: 1px solid rgba(var(--v-border-color), .18);
  border-radius: 8px;
  padding: 8px 10px;
  margin-bottom: 8px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  text-align: left;
  cursor: pointer;
  overflow: hidden;
}

.model-registry-detail-panel__version-choice:hover,
.model-registry-detail-panel__version-choice--selected {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), .06);
}

.model-registry-detail-panel__version-choice .v-chip,
.model-registry-detail-panel__version-choice > .text-caption {
  min-width: 0;
}

.model-registry-detail-panel__version-choice .v-chip {
  flex-shrink: 0;
  width: max-content;
  min-width: max-content;
  max-width: 100%;
  white-space: nowrap;
}

.model-registry-detail-panel__version-choice > .text-caption {
  grid-column: 1 / -1;
  display: block;
  width: 100%;
  min-width: 0;
  max-width: 100%;
  overflow: visible;
  text-overflow: clip;
  white-space: normal;
  overflow-wrap: anywhere;
  line-height: 1.25;
}

.model-registry-detail-panel__version-date {
  min-width: 0;
  max-width: 100%;
  overflow: visible;
  text-overflow: clip;
  white-space: normal;
  overflow-wrap: anywhere;
}

.model-registry-detail-panel__glance-grid {
  display: grid;
  grid-template-columns: minmax(170px, 1.5fr) minmax(108px, .8fr) minmax(128px, .95fr);
  gap: 8px;
}

.model-registry-detail-panel__glance-card {
  min-width: 0;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-detail-panel__glance-card .v-card-text {
  padding: 10px 12px;
}

.model-registry-detail-panel__glance-provenance-row {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 8px;
  align-items: baseline;
  min-width: 0;
  line-height: 1.35;
}

.model-registry-detail-panel__glance-provenance-row + .model-registry-detail-panel__glance-provenance-row {
  margin-top: 4px;
}

.model-registry-detail-panel__glance-provenance-row > :last-child {
  min-width: 0;
  overflow: visible;
  overflow-wrap: anywhere;
  white-space: normal;
  text-overflow: clip;
}

.model-registry-detail-panel__glance-artifact-name {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: .75rem !important;
  line-height: 1.25;
}

.model-registry-detail-panel__glance-artifact {
  min-width: 0;
}

.model-registry-detail-panel__glance-artifact-icon {
  flex: 0 0 auto;
  margin-top: 1px;
}

.model-registry-detail-panel__glance-card--artifact .v-card-text {
  padding-inline: 8px;
}

.model-registry-detail-panel__glance-metrics,
.model-registry-detail-panel__glance-metric {
  display: grid;
  gap: 4px;
}

.model-registry-detail-panel__glance-metric + .model-registry-detail-panel__glance-metric {
  margin-top: 10px;
}

.model-registry-detail-panel__fact-card,
.model-registry-detail-panel__audit {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-detail-panel__fact-card :deep(.v-card-title) {
  white-space: normal;
}

.model-registry-detail-panel__card-preview {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.model-registry-detail-panel__mobile-collapsible {
  display: none;
}

.model-registry-detail-panel__mobile-collapsible summary {
  display: flex;
  align-items: center;
  gap: 10px;
  list-style: none;
  cursor: pointer;
  padding: 14px 12px;
  border: 1px solid rgba(var(--v-border-color), .18);
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-detail-panel__mobile-collapsible summary::-webkit-details-marker {
  display: none;
}

.model-registry-detail-panel__collapse-icon {
  margin-left: auto;
}

.model-registry-detail-panel__mobile-collapsible[open] .model-registry-detail-panel__collapse-icon {
  transform: rotate(90deg);
}

.model-registry-detail-panel__rail {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 8px;
  position: relative;
}

.model-registry-detail-panel__rail::before {
  content: '';
  position: absolute;
  left: 10%;
  right: 10%;
  top: 17px;
  border-top: 1px solid rgba(var(--v-theme-primary), .35);
  z-index: 0;
}

.model-registry-detail-panel__rail-step {
  display: flex;
  flex-direction: column;
  align-items: center;
  position: relative;
  z-index: 1;
  color: rgb(var(--v-theme-on-surface-variant));
}

.model-registry-detail-panel__rail-step .v-avatar {
  background: rgb(var(--v-theme-surface));
}

.model-registry-detail-panel__rail-step--active {
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.model-registry-detail-panel__stage-select {
  width: 100%;
  margin-top: 6px;
}

.model-registry-detail-panel__field-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
}

.model-registry-detail-panel__field-row:has(.v-textarea) {
  grid-template-columns: minmax(0, 1fr) auto;
}

.model-registry-detail-panel__version-detail {
  border: 0 !important;
  box-shadow: none !important;
  background: transparent !important;
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-detail-panel__version-detail > .v-card-title,
.model-registry-detail-panel__version-detail > .v-card-text {
  padding-inline: 0;
}

.model-registry-detail-panel__version-cards .v-card {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-detail-panel__version-chip {
  white-space: nowrap;
}

.model-registry-detail-panel__actions .v-btn {
  min-width: 0;
  text-transform: none !important;
  letter-spacing: normal !important;
}

.model-registry-detail-panel__actions .v-btn :deep(.v-btn__content) {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  overflow-wrap: normal;
  text-transform: none !important;
  letter-spacing: normal !important;
  text-align: center;
  line-height: 1.2;
}

.model-registry-detail-panel__action-wide,
.model-registry-detail-panel__action-compact {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-transform: none !important;
}

.min-width-0 {
  min-width: 0;
}

@media (min-width: 1280px) {
  .model-registry-detail-panel__desktop-redundant {
    display: none !important;
  }

  .model-registry-detail-panel__version-overview {
    grid-template-columns: 118px minmax(0, 1fr);
  }

  .model-registry-detail-panel__version-title,
  .model-registry-detail-panel__version-meta,
  .model-registry-detail-panel__version-description {
    display: none !important;
  }

  .model-registry-detail-panel__version-detail {
    border: 0 !important;
    box-shadow: none !important;
    background: transparent !important;
    margin-top: 14px !important;
  }
}

@media (min-width: 960px) {
  .model-registry-detail-panel__header {
    position: relative;
    padding-right: 44px;
  }

  .model-registry-detail-panel__close--desktop {
    display: inline-flex !important;
    position: absolute;
    top: -6px;
    right: -6px;
    flex: 0 0 auto;
  }

  .model-registry-detail-panel__version-choice {
    min-height: 52px;
    padding: 6px 8px;
    margin-bottom: 6px;
  }

  .model-registry-detail-panel__version-choice > .text-caption {
    grid-column: 1 / -1;
    justify-self: start;
    white-space: normal;
    font-size: .68rem;
    width: 100%;
    min-width: 0;
    max-width: 100%;
    overflow: visible;
    text-overflow: clip;
    overflow-wrap: anywhere;
  }

  .model-registry-detail-panel__version-title,
  .model-registry-detail-panel__version-meta,
  .model-registry-detail-panel__version-description {
    display: none !important;
  }

  .model-registry-detail-panel__version-detail {
    border: 0 !important;
    box-shadow: none !important;
    background: transparent !important;
    margin-top: 14px !important;
  }

  .model-registry-detail-panel__actions {
    display: grid !important;
    grid-template-columns: repeat(auto-fit, minmax(112px, 1fr));
    gap: 8px !important;
  }

  .model-registry-detail-panel__actions .v-btn {
    width: 100%;
    padding-inline: 8px;
    font-size: .72rem;
    min-height: 40px;
  }

  .model-registry-detail-panel__actions .v-btn :deep(.v-btn__content),
  .model-registry-detail-panel__actions .model-registry-detail-panel__action-wide {
    overflow: visible;
    text-overflow: clip;
    white-space: normal;
    overflow-wrap: anywhere;
  }

  /* P14 详情稿首屏在操作区结束；签名/卡片编辑器、别名与下载可用性位于
     版本详情卡底部（首屏之外），桌面/平板可展开使用，移动端仍走折叠摘要布局。 */
}

@media (min-width: 1280px) and (max-width: 1359px) {
  /* 1280px 时侧栏、模型列表和详情栏共同占用桌面宽度；三张摘要卡必须
     在详情内容列内重新分配空间，不能用最小宽度把制品卡推出视口。 */
  .model-registry-detail-panel__version-overview {
    grid-template-columns: minmax(0, 1fr);
  }

  .model-registry-detail-panel__version-history {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: flex-start;
    padding-bottom: 16px;
    border-bottom: 1px solid rgba(var(--v-border-color), .18);
  }

  .model-registry-detail-panel__version-history > .text-caption {
    width: 100%;
    margin-bottom: 0 !important;
  }

  .model-registry-detail-panel__version-choice-row {
    flex: 0 1 180px;
    min-width: 150px;
  }

  .model-registry-detail-panel__version-choice {
    margin-bottom: 0;
  }

  .model-registry-detail-panel__glance-grid {
    grid-template-columns: minmax(170px, 1.5fr) minmax(108px, .8fr) minmax(128px, .95fr);
  }

  .model-registry-detail-panel__actions {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }

  .model-registry-detail-panel__actions .v-btn :deep(.v-btn__content),
  .model-registry-detail-panel__actions .model-registry-detail-panel__action-wide {
    overflow: visible;
    text-overflow: clip;
    white-space: normal;
    overflow-wrap: anywhere;
  }
}

@media (min-width: 960px) and (max-width: 1279px) {
  .model-registry-detail-panel__desktop-version-heading {
    visibility: hidden;
    margin-top: 0 !important;
  }

  .model-registry-detail-panel__header-owner-meta,
  .model-registry-detail-panel__version-glance > .text-caption {
    display: none;
  }

  .model-registry-detail-panel__version-glance .model-registry-detail-panel__glance-card--provenance,
  .model-registry-detail-panel__version-glance .model-registry-detail-panel__glance-card--metrics {
    display: none;
  }

  .model-registry-detail-panel__version-glance .model-registry-detail-panel__glance-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .model-registry-detail-panel__version-history {
    padding-top: 13px;
  }

  .model-registry-detail-panel__version-choice {
    min-height: 36px;
    padding: 4px 8px;
    margin-bottom: 4px;
  }

  .model-registry-detail-panel__version-detail {
    margin-top: 6px !important;
  }

  .model-registry-detail-panel__facts {
    margin-top: 14px !important;
  }

  .model-registry-detail-panel__lineage-note {
    display: none !important;
  }

  .model-registry-detail-panel__provenance-value {
    max-width: none;
    white-space: nowrap;
  }

  .model-registry-detail-panel__provenance-row :deep(.v-list-item__content),
  .model-registry-detail-panel__provenance-row :deep(.v-list-item__append) {
    min-width: 0;
  }

  .model-registry-detail-panel__fact-card .v-btn {
    display: none !important;
  }
}

@media (max-width: 599px) {
  .model-registry-detail-panel {
    padding: 16px;
  }

  .model-registry-detail-panel__field-row {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
  }

  .model-registry-detail-panel__field-row .v-text-field:nth-child(3) {
    grid-column: 1 / -1;
  }

  .model-registry-detail-panel__rail {
    gap: 2px;
  }

  .model-registry-detail-panel__rail-step .text-caption {
    font-size: .68rem !important;
  }

  .model-registry-detail-panel__facts-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .model-registry-detail-panel__metric-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .model-registry-detail-panel__version-overview {
    grid-template-columns: minmax(0, 1fr);
  }

  .model-registry-detail-panel__glance-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .model-registry-detail-panel__provenance-value {
    max-width: 54%;
  }

  .model-registry-detail-panel__actions {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 959px) {
  .model-registry-detail-panel {
    padding: 26px;
  }

  .model-registry-detail-panel__header {
    gap: 20px !important;
    min-height: 70px;
  }

  .model-registry-detail-panel__model-icon {
    width: 70px !important;
    height: 70px !important;
  }

  .model-registry-detail-panel__model-icon :deep(.v-icon) {
    font-size: 32px !important;
  }

  .model-registry-detail-panel__header-title-row {
    display: block !important;
  }

  .model-registry-detail-panel__header h2 {
    font-size: 28px !important;
    line-height: 36px;
  }

  .model-registry-detail-panel__version-chip--desktop {
    display: none !important;
  }

  .model-registry-detail-panel__header-meta {
    display: flex !important;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
    margin-top: 3px !important;
    min-height: 28px;
  }

  .model-registry-detail-panel__version-chip--mobile {
    display: inline-flex !important;
  }

  .model-registry-detail-panel__mobile-body {
    margin: 29px 0 0;
    padding: 24px;
    border: 1px solid rgba(var(--v-border-color), .18);
    border-radius: 10px;
    background: rgb(var(--v-theme-surface));
  }

  .model-registry-detail-panel__mobile-body {
    padding-top: 33px;
  }

  .model-registry-detail-panel__mobile-body > .v-divider {
    display: none;
  }

  .model-registry-detail-panel__header h2 {
    font-size: 28px;
    line-height: 36px;
  }

  .model-registry-detail-panel__header-meta-mobile {
    font-size: 15px;
    line-height: 22px;
  }

  .model-registry-detail-panel__lifecycle {
    margin-top: 0 !important;
    padding: 0 0 28px;
  }

  .model-registry-detail-panel__lifecycle > div:first-child,
  .model-registry-detail-panel__mobile-body > .d-flex.align-center h3 {
    font-size: 18px !important;
    line-height: 28px;
  }

  .model-registry-detail-panel__rail {
    gap: 4px;
  }

  .model-registry-detail-panel__rail::before {
    top: 24px;
    left: 9%;
    right: 9%;
  }

  .model-registry-detail-panel__rail-step .v-avatar {
    width: 48px !important;
    height: 48px !important;
  }

  .model-registry-detail-panel__rail-step .text-caption {
    margin-top: 8px !important;
    font-size: 16px !important;
    line-height: 24px;
  }

  .model-registry-detail-panel__rail-step .model-registry-detail-panel__stage-caption {
    margin-top: 4px;
    font-size: 15px;
    line-height: 20px;
  }

  .model-registry-detail-panel__mobile-body > .d-flex.align-center.mt-5 {
    margin-top: 48px !important;
    margin-bottom: 8px !important;
  }

  .model-registry-detail-panel__version-history {
    padding-bottom: 24px;
    border-bottom: 1px solid rgba(var(--v-border-color), .18);
  }

  .model-registry-detail-panel__version-history > .text-caption {
    display: none;
  }

  .model-registry-detail-panel__version-choice {
    min-height: 46px;
    padding: 10px 16px;
  }

  .model-registry-detail-panel__facts {
    margin-top: 17px !important;
  }

  .model-registry-detail-panel__provenance-card,
  .model-registry-detail-panel__fact-card {
    border-radius: 8px;
  }

  .model-registry-detail-panel__provenance-card :deep(.v-card-title),
  .model-registry-detail-panel__fact-card :deep(.v-card-title) {
    padding: 4px 14px;
    font-size: 18px !important;
    line-height: 28px;
  }

  .model-registry-detail-panel__provenance-row {
    min-height: 48px;
    display: grid !important;
    grid-template-columns: 28px minmax(0, 1fr) minmax(0, 1.1fr);
    column-gap: 8px;
    padding-inline: 12px !important;
  }

  .model-registry-detail-panel__provenance-row :deep(.v-list-item__prepend) {
    grid-column: 1;
    min-width: 28px;
  }

  .model-registry-detail-panel__provenance-row :deep(.v-list-item__content) {
    grid-column: 2;
    min-width: 0;
  }

  .model-registry-detail-panel__provenance-row :deep(.v-list-item__append) {
    grid-column: 3;
    width: auto;
    flex: none;
    min-width: 0;
  }

  .model-registry-detail-panel__provenance-row .v-list-item-title,
  .model-registry-detail-panel__provenance-value {
    font-size: 16px !important;
    line-height: 24px;
  }

  .model-registry-detail-panel__provenance-value {
    max-width: none;
    width: 100%;
    white-space: normal;
    overflow-wrap: anywhere;
    text-overflow: clip;
  }

  .model-registry-detail-panel__provenance-row :deep(.v-list-item__append) {
    flex: none;
    width: auto;
    min-width: 0;
    justify-content: flex-end;
  }

  .model-registry-detail-panel__metric-card .v-card-text {
    padding: 18px 14px !important;
  }

  .model-registry-detail-panel__metric-card .text-caption {
    font-size: 14px !important;
    line-height: 22px;
  }

  .model-registry-detail-panel__metric-card .text-h6 {
    font-size: 22px !important;
    line-height: 30px;
  }

  .model-registry-detail-panel__lineage-note,
  .model-registry-detail-panel__fact-card .v-btn {
    display: none !important;
  }

  .model-registry-detail-panel__evaluation-heading {
    margin-top: 25px !important;
    margin-bottom: 8px !important;
  }

  .model-registry-detail-panel__evaluation-heading .text-subtitle-2,
  .model-registry-detail-panel__actions-heading {
    font-size: 18px !important;
    line-height: 28px;
  }

  .model-registry-detail-panel__mobile-collapsible {
    margin-top: 24px !important;
  }

  .model-registry-detail-panel__mobile-collapsible summary {
    padding: 18px 14px;
    font-size: 18px !important;
    line-height: 24px;
  }

  .model-registry-detail-panel__actions-heading {
    margin-top: 32px !important;
    margin-bottom: 12px !important;
    font-size: 18px !important;
    line-height: 28px;
  }

  .model-registry-detail-panel__actions {
    margin-top: 0 !important;
  }

  .model-registry-detail-panel__model-icon,
  .model-registry-detail-panel__mobile-version,
  .model-registry-detail-panel__close--mobile,
  .model-registry-detail-panel__admin-menu,
  .model-registry-detail-panel__stage-caption {
    display: inline-flex;
  }

  .model-registry-detail-panel__stage-caption {
    display: block;
    color: rgb(var(--v-theme-on-surface-variant));
    font-size: .72rem;
    line-height: 1.2;
    text-align: center;
  }

  .model-registry-detail-panel__model-icon {
    flex: 0 0 auto;
  }

  .model-registry-detail-panel__close--desktop,
  .model-registry-detail-panel__active-chip,
  .model-registry-detail-panel__version-chip-wide,
  .model-registry-detail-panel__header-meta-desktop,
  .model-registry-detail-panel__header-description,
  .model-registry-detail-panel__header-side-meta {
    display: none;
  }

  .model-registry-detail-panel__version-chip,
  .model-registry-detail-panel__version-chip-mobile,
  .model-registry-detail-panel__header-meta-mobile,
  .model-registry-detail-panel__versions-mobile,
  .model-registry-detail-panel__action-compact,
  .model-registry-detail-panel__provenance-label-mobile,
  .model-registry-detail-panel__artifact-label-mobile,
  .model-registry-detail-panel__evaluation-label-mobile,
  .model-registry-detail-panel__model-card-label-mobile,
  .model-registry-detail-panel__provenance-title-mobile {
    display: inline-flex;
  }

  .model-registry-detail-panel__versions-wide,
  .model-registry-detail-panel__action-wide,
  .model-registry-detail-panel__download-availability,
  .model-registry-detail-panel__provenance-label-wide,
  .model-registry-detail-panel__artifact-label-wide,
  .model-registry-detail-panel__evaluation-label-wide,
  .model-registry-detail-panel__model-card-label-wide,
  .model-registry-detail-panel__provenance-title-wide {
    display: none;
  }

  .model-registry-detail-panel__version-overview {
    display: block;
  }

  .model-registry-detail-panel__version-glance {
    display: none;
  }

  .model-registry-detail-panel__version-history {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }

  .model-registry-detail-panel__version-history > .text-caption {
    width: 100%;
  }

  .model-registry-detail-panel__version-choice {
    width: auto;
    min-width: 64px;
    min-height: 40px;
    display: inline-flex;
    gap: 6px;
    margin: 0;
    padding: 8px 12px;
  }

  .model-registry-detail-panel__version-choice .v-chip,
  .model-registry-detail-panel__version-choice > .text-caption {
    display: none;
  }

  /* 版本行重构后 stage v-select 是 __version-choice 的兄弟节点；
     移动端草稿保真：紧凑版本选择行不展示阶段下拉（同重构前行为）。 */
  .model-registry-detail-panel__version-choice-row .v-select {
    display: none;
  }

  .model-registry-detail-panel__version-detail {
    border: 0 !important;
    box-shadow: none !important;
    background: transparent !important;
    margin-top: 14px !important;
  }

  .model-registry-detail-panel__version-title,
  .model-registry-detail-panel__version-close {
    display: none !important;
  }

  .model-registry-detail-panel__version-detail :deep(.v-card-text) {
    padding: 0;
  }

  .model-registry-detail-panel__version-meta,
  .model-registry-detail-panel__version-description,
  .model-registry-detail-panel__desktop-version-heading {
    display: none !important;
  }

  .model-registry-detail-panel__desktop-version-heading {
    display: flex !important;
  }

  .model-registry-detail-panel__desktop-model-card-summary,
  .model-registry-detail-panel__desktop-audit-section,
  .model-registry-detail-panel__advanced-editors,
  .model-registry-detail-panel__aliases-section {
    display: none;
  }

  .model-registry-detail-panel__mobile-collapsible {
    display: block;
  }

  .model-registry-detail-panel__actions {
    display: grid !important;
    grid-template-columns: 1.2fr 1fr 1fr 1.3fr;
    gap: 8px !important;
  }

  .model-registry-detail-panel__actions .v-btn {
    width: 100%;
    min-width: 0;
    min-height: 52px;
    height: 52px;
    padding-inline: 6px;
    font-size: .9rem;
  }

  .model-registry-detail-panel__primary-action {
    background: transparent !important;
    color: rgb(var(--v-theme-primary)) !important;
    border: 1px solid rgba(var(--v-theme-primary), .72) !important;
    box-shadow: none !important;
  }
}

@media (max-width: 599px) {
  .model-registry-detail-panel {
    padding: 16px;
  }

  .model-registry-detail-panel__header {
    position: relative;
    gap: 8px !important;
    min-height: 52px;
  }

  .model-registry-detail-panel__model-icon {
    width: 48px !important;
    height: 48px !important;
  }

  .model-registry-detail-panel__model-icon :deep(.v-icon) {
    font-size: 24px !important;
  }

  .model-registry-detail-panel__header h2 {
    max-width: none;
    font-size: 1.15rem !important;
    line-height: 24px;
    overflow: visible;
    text-overflow: clip;
    white-space: normal;
    overflow-wrap: anywhere;
  }

  .model-registry-detail-panel__admin-menu,
  .model-registry-detail-panel__close--mobile {
    position: absolute;
    top: 0;
  }

  .model-registry-detail-panel__admin-menu {
    right: 36px;
  }

  .model-registry-detail-panel__close--mobile {
    right: 0;
  }

  .model-registry-detail-panel__mobile-body {
    padding: 16px;
  }

  .model-registry-detail-panel__rail {
    gap: 2px;
  }

  .model-registry-detail-panel__rail::before {
    top: 19px;
  }

  .model-registry-detail-panel__rail-step .v-avatar {
    width: 38px !important;
    height: 38px !important;
  }

  .model-registry-detail-panel__rail-step .text-caption {
    font-size: .72rem !important;
    line-height: 18px;
    white-space: nowrap;
  }

  .model-registry-detail-panel__rail-step .model-registry-detail-panel__stage-caption {
    font-size: .68rem;
    line-height: 16px;
    white-space: nowrap;
  }

  .model-registry-detail-panel__actions {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .model-registry-detail-panel__provenance-value,
  .model-registry-detail-panel__glance-artifact-name {
    max-width: none !important;
    overflow: visible !important;
    overflow-wrap: anywhere;
    text-overflow: clip !important;
    white-space: normal !important;
  }

  .model-registry-detail-panel__provenance-row :deep(.v-list-item__append) {
    align-self: start;
    padding-top: 12px;
  }
}
</style>
