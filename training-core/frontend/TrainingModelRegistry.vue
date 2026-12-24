<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { trainingApiErrorCode, trainingApiErrorStatus, trainingApiErrorMessage, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { useGuardedArtifactDownload, openArtifactDownload } from './composables/useGuardedArtifactDownload.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import {
  classifyTransitionResponse,
  parseDownloadUrlResponse,
  parseModelAliases,
  parseModelCard,
  parseModelSignature,
  parseModelVersion,
  parseModelVersions,
  parseModelRegistrySourceArtifacts,
  parseModelRegistrySourceJobs,
  parseOptionalModelCard,
  parseOptionalModelSignature,
  parsePromotionRequests,
  parseRegisteredModels,
} from './composables/modelRegistryParsers.ts'
import { parseProjectName } from './composables/codeDeliveryParsers.ts'
import { parseTrackingRunsResponse, type TrackingRunListItem } from './utils/runTracking.ts'
import ModelRegistryDetailPanel from './components/ModelRegistryDetailPanel.vue'
import ModelRegistryList from './components/ModelRegistryList.vue'
import type {
  ModelAlias,
  ModelCard,
  ModelSignature,
  ModelVersion,
  ModelRegistrySourceArtifactOption,
  ModelRegistrySourceJobOption,
  PromotionRequest,
  RegisteredModel,
} from './types/modelRegistry.ts'

const props = defineProps<{ projectId: string }>()
const { apiCall, confirm, hasPermission, showError, showSuccess, showWarning, showInfo } = useTrainingApi()
const { t } = useTrainingI18n()
const guardedDownload = useGuardedArtifactDownload()
const route = useRoute()
const router = useRouter()

const loading = shallowRef(false)
const loadingPromotions = shallowRef(false)
const loadingVersions = shallowRef(false)
const loadingVersionDetail = shallowRef(false)
const savingSignature = shallowRef(false)
const savingCard = shallowRef(false)
const creating = shallowRef(false)
const creatingVersion = shallowRef(false)
const loadError = shallowRef('')
const promotionError = shallowRef('')
const versionsError = shallowRef('')
const versionDetailError = shallowRef('')
const aliasesError = shallowRef('')
const formError = shallowRef('')
const projectName = shallowRef('')
const sourceLoadError = shallowRef('')
const sourceLoading = shallowRef(false)
const sourceArtifactsLoading = shallowRef(false)

const items = ref<RegisteredModel[]>([])
const promotionRequests = ref<PromotionRequest[]>([])
const selectedModel = shallowRef<RegisteredModel | null>(null)
const selectedVersion = shallowRef<ModelVersion | null>(null)
const versions = ref<ModelVersion[]>([])
const aliases = ref<ModelAlias[]>([])
const signature = shallowRef<ModelSignature | null>(null)
const card = shallowRef<ModelCard | null>(null)
const sourceJobs = ref<ModelRegistrySourceJobOption[]>([])
const sourceRuns = ref<TrackingRunListItem[]>([])
const sourceArtifacts = ref<ModelRegistrySourceArtifactOption[]>([])

const showCreate = shallowRef(false)
const showCreateVersion = shallowRef(false)
const createForm = reactive({ name: '', description: '', visibility: 'project' as RegisteredModel['visibility'] })
const versionForm = reactive({ description: '', jobId: '', runId: '', artifactId: '' })
let versionDetailRequestId = 0

const canWrite = computed(() => hasPermission('plugin.training-core.model.write'))
const canAdmin = computed(() => hasPermission('plugin.training-core.model.admin'))
// 辅助上下文读取（项目面包屑 / 来源 Run / 来源制品）需要 model.read 之外的权限；
// 仅持 model.read 的只读用户若真实发起这些请求，宿主拦截器会弹出 403 错误提示。
// 这里按权限预检静默降级：面包屑退回通用项目文案、来源显示「来源未绑定」。
const canReadProjectContext = computed(() => hasPermission('plugin.training-core.project.read'))
const canReadJobContext = computed(() => hasPermission('plugin.training-core.job.read'))
const canReadTrackingContext = computed(() => hasPermission('plugin.training-core.tracking.read'))
const canReadArtifactContext = computed(() => hasPermission('plugin.training-core.artifact.read'))
const sourceJobOptions = computed(() => sourceJobs.value.map(job => ({
  title: job.entrypoint.trim() || t('training_core.modelRegistry.sourceJobFallback'),
  value: job.id,
  props: {
    subtitle: `${job.state} · ${job.dataset_version_labels.join(', ') || t('training_core.modelRegistry.sourceNotBound')}`,
  },
})))
const sourceRunOptions = computed(() => sourceRuns.value
  .filter(run => !versionForm.jobId || run.job_id === versionForm.jobId)
  .map(run => ({
    title: run.name || t('training_core.modelRegistry.sourceRunFallback'),
    value: run.id,
    props: { subtitle: `${run.status} · ${run.framework || t('training_core.common.unset')}` },
  })))
const sourceArtifactOptions = computed(() => sourceArtifacts.value.map(artifact => ({
  title: artifact.name,
  value: artifact.id,
  props: {
    subtitle: `${artifact.artifact_type} · ${formatBytes(artifact.size_bytes)}`,
  },
})))
const selectedSourceJob = computed(() => sourceJobs.value.find(job => job.id === versionForm.jobId) || null)
const fullScreenDetailDialog = ref(false)
const detailDialogOpen = computed({
  get: () => Boolean(selectedModel.value),
  set: (isOpen: boolean) => {
    if (!isOpen) closeModel()
  },
})
let detailDialogQuery: MediaQueryList | null = null

function updateMobileDetailViewport(): void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  fullScreenDetailDialog.value = window.matchMedia('(max-width: 959px)').matches
}

function handleMobileDetailViewportChange(event: MediaQueryListEvent): void {
  fullScreenDetailDialog.value = event.matches
}

function queryValue(value: unknown): string {
  return typeof value === 'string' && value.trim() ? value : ''
}

async function syncSelectionQuery(modelId: string | null, versionId: string | null, replace = false): Promise<void> {
  const query = { ...route.query }
  if (modelId) query.modelId = modelId
  else delete query.modelId
  if (versionId) query.versionId = versionId
  else delete query.versionId
  const navigate = replace ? router.replace : router.push
  await navigate({ query })
}

async function applyRouteSelection(): Promise<void> {
  const modelId = queryValue(route.query.modelId)
  const versionId = queryValue(route.query.versionId)
  if (!modelId) {
    if (selectedModel.value) closeModel(false)
    return
  }
  const model = items.value.find(item => item.id === modelId)
  if (!model) {
    await syncSelectionQuery(null, null, true)
    return
  }
  if (selectedModel.value?.id !== model.id) {
    await openModel(model, false, versionId || null)
    return
  }
  if (!versionId || !versions.value.length) return
  const version = versions.value.find(item => item.id === versionId)
  if (version && selectedVersion.value?.id !== version.id) {
    selectedVersion.value = version
    signature.value = null
    card.value = null
    await loadVersionDetails(version)
  }
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.models.list(props.projectId)),
      { silent: true },
    )
    const models = parseRegisteredModels(response)
    items.value = models
    if (selectedModel.value) {
      const refreshed = models.find(model => model.id === selectedModel.value?.id)
      if (refreshed) selectedModel.value = refreshed
      else closeModel()
    }
    await applyRouteSelection()
  } catch {
    loadError.value = t('training_core.modelRegistry.errors.loadFailed')
  } finally {
    loading.value = false
  }
}

async function loadProjectContext(): Promise<void> {
  if (!canReadProjectContext.value) {
    // 无 project.read：不发请求，面包屑退回到通用项目文案（避免宿主 403 提示）。
    projectName.value = ''
    return
  }
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.projects.detail(props.projectId)),
      { silent: true },
    )
    projectName.value = parseProjectName(response)
  } catch {
    // 注册模型列表仍可独立使用；面包屑退回到通用项目文案。
    projectName.value = ''
  }
}

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MB`
  return `${(value / (1024 * 1024 * 1024)).toFixed(1)} GB`
}

async function loadSourceArtifacts(jobId: string): Promise<void> {
  sourceArtifacts.value = []
  if (!jobId) return
  if (!canReadArtifactContext.value) {
    // 无 artifact.read：制品选择器保持空（来源可选），不发请求避免宿主 403 提示。
    return
  }
  sourceArtifactsLoading.value = true
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.jobs.artifacts(jobId)),
      { silent: true },
    )
    sourceArtifacts.value = parseModelRegistrySourceArtifacts(response)
      .filter(item => item.artifact_type === 'model' || item.artifact_type === 'checkpoint')
  } catch {
    sourceLoadError.value = t('training_core.modelRegistry.errors.sourceArtifactsLoadFailed')
  } finally {
    sourceArtifactsLoading.value = false
  }
}

async function loadVersionSources(): Promise<void> {
  sourceLoading.value = true
  sourceLoadError.value = ''
  try {
    // 按权限预检：无对应读权限时跳过该请求（来源下拉为空、来源显示「来源未绑定」），
    // 避免只读用户在创建版本对话框收到宿主 403 错误提示。
    const [jobsResult, runsResult] = await Promise.allSettled([
      canReadJobContext.value
        ? apiCall<unknown>(
          client => client.get<unknown>(trainingEndpoints.jobs.list({ project_id: props.projectId, page: 1, pageSize: 200 })),
          { silent: true },
        )
        : Promise.resolve(null),
      canReadTrackingContext.value
        ? apiCall<unknown>(
          client => client.get<unknown>(trainingEndpoints.tracking.runs(props.projectId, { limit: 200 })),
          { silent: true },
        )
        : Promise.resolve(null),
    ])
    if (jobsResult.status === 'fulfilled' && jobsResult.value !== null) sourceJobs.value = parseModelRegistrySourceJobs(jobsResult.value)
    if (runsResult.status === 'fulfilled' && runsResult.value !== null) sourceRuns.value = parseTrackingRunsResponse(runsResult.value)
    if (jobsResult.status === 'rejected' && runsResult.status === 'rejected') {
      sourceLoadError.value = t('training_core.modelRegistry.errors.sourcesLoadFailed')
    }
  } catch {
    sourceJobs.value = []
    sourceRuns.value = []
    sourceLoadError.value = t('training_core.modelRegistry.errors.sourcesLoadFailed')
  } finally {
    sourceLoading.value = false
  }
}

function resetVersionForm(): void {
  versionForm.description = ''
  versionForm.jobId = ''
  versionForm.runId = ''
  versionForm.artifactId = ''
  sourceArtifacts.value = []
  sourceLoadError.value = ''
  formError.value = ''
}

function openCreateVersionDialog(): void {
  resetVersionForm()
  showCreateVersion.value = true
  void loadVersionSources()
}

async function handleSourceJobChange(value: unknown): Promise<void> {
  const jobId = typeof value === 'string' ? value : ''
  versionForm.jobId = jobId
  versionForm.artifactId = ''
  if (versionForm.runId && !sourceRuns.value.some(run => run.id === versionForm.runId && run.job_id === jobId)) {
    versionForm.runId = ''
  }
  await loadSourceArtifacts(jobId)
}

function handleSourceRunChange(value: unknown): void {
  const runId = typeof value === 'string' ? value : ''
  versionForm.runId = runId
  const run = sourceRuns.value.find(item => item.id === runId)
  if (run?.job_id && sourceJobs.value.some(job => job.id === run.job_id)) {
    versionForm.jobId = run.job_id
    void loadSourceArtifacts(run.job_id)
  }
}

async function loadPromotionRequests(): Promise<void> {
  loadingPromotions.value = true
  promotionError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.promotionRequests.list(props.projectId)),
      { silent: true },
    )
    promotionRequests.value = parsePromotionRequests(response)
  } catch {
    promotionError.value = t('training_core.modelRegistry.errors.promotionsLoadFailed')
  } finally {
    loadingPromotions.value = false
  }
}

async function openModel(model: RegisteredModel, syncRoute = true, requestedVersionId: string | null = null): Promise<void> {
  if (syncRoute) await syncSelectionQuery(model.id, null)
  selectedModel.value = model
  selectedVersion.value = null
  signature.value = null
  card.value = null
  versions.value = []
  aliases.value = []
  await Promise.all([loadVersions(model.id), loadAliases()])
  if (selectedModel.value?.id === model.id && !selectedVersion.value && versions.value[0]) {
    const preferredVersion = requestedVersionId
      ? versions.value.find(version => version.id === requestedVersionId) || versions.value[0]
      : versions.value[0]
    selectedVersion.value = preferredVersion
    // A deep link with an unknown version must be normalized to the version
    // actually selected instead of leaving a stale query in the address bar.
    if (syncRoute || requestedVersionId !== null) {
      await syncSelectionQuery(model.id, preferredVersion.id, true)
    }
    await loadVersionDetails(preferredVersion)
  }
}

function closeModel(syncRoute = true): void {
  if (syncRoute) void syncSelectionQuery(null, null, true)
  versionDetailRequestId += 1
  loadingVersionDetail.value = false
  selectedModel.value = null
  selectedVersion.value = null
  signature.value = null
  card.value = null
  versions.value = []
  aliases.value = []
  versionsError.value = ''
  versionDetailError.value = ''
  aliasesError.value = ''
}

async function loadVersions(modelId: string): Promise<void> {
  loadingVersions.value = true
  versionsError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.modelVersions.list(modelId)),
      { silent: true },
    )
    const loadedVersions = parseModelVersions(response)
    versions.value = loadedVersions
    if (selectedVersion.value) {
      selectedVersion.value = versions.value.find(version => version.id === selectedVersion.value?.id) || null
    }
  } catch {
    versionsError.value = t('training_core.modelRegistry.errors.versionsLoadFailed')
  } finally {
    loadingVersions.value = false
  }
}

async function loadAliases(): Promise<void> {
  if (!selectedModel.value) return
  aliasesError.value = ''
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.modelAliases.list(selectedModel.value!.id)),
      { silent: true },
    )
    aliases.value = parseModelAliases(response)
  } catch {
    aliasesError.value = t('training_core.modelRegistry.errors.aliasesLoadFailed')
  }
}

async function selectVersion(version: ModelVersion): Promise<void> {
  if (selectedVersion.value?.id === version.id) {
    await syncSelectionQuery(selectedModel.value?.id || null, null, true)
    versionDetailRequestId += 1
    loadingVersionDetail.value = false
    selectedVersion.value = null
    signature.value = null
    card.value = null
    return
  }
  selectedVersion.value = version
  signature.value = null
  card.value = null
  await syncSelectionQuery(selectedModel.value?.id || null, version.id, true)
  await loadVersionDetails(version)
}

async function loadVersionDetails(version: ModelVersion): Promise<void> {
  const requestId = ++versionDetailRequestId
  versionDetailError.value = ''
  loadingVersionDetail.value = true
  try {
    const [detail, loadedSignature, loadedCard] = await Promise.all([
      apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.modelVersions.detail(version.id)), { silent: true }),
      apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.modelSignature.get(version.id)), { silent: true }),
      apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.modelCard.get(version.id)), { silent: true }),
    ])
    if (requestId !== versionDetailRequestId || selectedVersion.value?.id !== version.id) return
    const parsedDetail = parseModelVersion(detail)
    selectedVersion.value = parsedDetail
    signature.value = parseOptionalModelSignature(loadedSignature)
    card.value = parseOptionalModelCard(loadedCard)
  } catch {
    if (requestId === versionDetailRequestId) {
      versionDetailError.value = t('training_core.modelRegistry.errors.versionDetailLoadFailed')
    }
  } finally {
    if (requestId === versionDetailRequestId) loadingVersionDetail.value = false
  }
}

async function retryVersionDetails(): Promise<void> {
  if (selectedVersion.value) await loadVersionDetails(selectedVersion.value)
}

async function retryModelDetails(): Promise<void> {
  if (!selectedModel.value) return
  await Promise.all([loadVersions(selectedModel.value.id), loadAliases()])
  // 初始打开时若版本列表加载失败，没有选中任何版本。
  // 重试成功后补齐版本选择与详情加载，与 openModel 的正常路径保持一致。
  if (selectedModel.value && !selectedVersion.value && versions.value[0]) {
    const preferredVersion = versions.value[0]
    selectedVersion.value = preferredVersion
    await syncSelectionQuery(selectedModel.value.id, preferredVersion.id, true)
    await loadVersionDetails(preferredVersion)
  }
}

async function create(): Promise<void> {
  if (!canWrite.value) return
  const name = createForm.name.trim()
  if (!name) {
    formError.value = t('training_core.modelRegistry.validation.nameRequired')
    return
  }
  creating.value = true
  formError.value = ''
  try {
    await apiCall(client => client.post(
      trainingEndpoints.models.create(props.projectId),
      { name, description: createForm.description.trim(), visibility: createForm.visibility },
    ))
    showCreate.value = false
    resetCreateForm()
    await load()
    showSuccess(t('training_core.modelRegistry.messages.created'))
  } catch {
    formError.value = t('training_core.modelRegistry.errors.createFailed')
  } finally {
    creating.value = false
  }
}

function resetCreateForm(): void {
  createForm.name = ''
  createForm.description = ''
  createForm.visibility = 'project'
  formError.value = ''
}

async function createVersion(): Promise<void> {
  if (!canWrite.value || !selectedModel.value) return
  const modelId = selectedModel.value.id
  creatingVersion.value = true
  formError.value = ''
  try {
    const payload: Record<string, string> = { description: versionForm.description.trim() }
    if (versionForm.jobId) payload.source_job_id = versionForm.jobId
    if (versionForm.runId) payload.source_run_id = versionForm.runId
    if (versionForm.artifactId) payload.source_artifact_id = versionForm.artifactId
    await apiCall(client => client.post(
      trainingEndpoints.modelVersions.create(selectedModel.value!.id),
      payload,
    ))
    showCreateVersion.value = false
    resetVersionForm()
    await loadVersions(modelId)
    if (versions.value[0]) {
      selectedVersion.value = versions.value[0]
      await syncSelectionQuery(modelId, versions.value[0].id, true)
      await loadVersionDetails(versions.value[0])
    }
    // A new version changes the list's latest-version summary as well as the
    // detail pane. Refresh the real list contract so it cannot keep showing
    // the previous latest version until the user manually refreshes.
    await load()
    showSuccess(t('training_core.modelRegistry.messages.versionCreated'))
  } catch {
    formError.value = t('training_core.modelRegistry.errors.createVersionFailed')
  } finally {
    creatingVersion.value = false
  }
}

interface PromotionTarget {
  version: ModelVersion
  toStage: string
  approvalToken?: string
}

// 晋级需走审批，且 409 冲突重提需要携带新的 approval_token，
// 宿主 confirm 只能返回 bool 无法收集输入，因此使用本地确认对话框。
const showPromotionDialog = ref(false)
const promotionSubmitting = ref(false)
const promotionDialogReason = ref('')
const promotionDialogConflict = ref('')
const promotionTarget = ref<PromotionTarget | null>(null)
const promotionNeedsApproval = computed(() => {
  const target = promotionTarget.value
  return (target?.version.stage === 'staging' && target.toStage === 'prod')
    || (target?.version.stage === 'prod' && target.toStage === 'archived')
})

function openPromotionDialog(target: PromotionTarget, conflictMessage = ''): void {
  promotionTarget.value = target
  promotionDialogReason.value = ''
  promotionDialogConflict.value = conflictMessage
  showPromotionDialog.value = true
}

async function transitionStage(version: ModelVersion, stage: string): Promise<void> {
  if (!canWrite.value || stage === version.stage) return
  openPromotionDialog({ version, toStage: stage })
}

function newPromotionToken(): string {
  try {
    return crypto.randomUUID()
  } catch {
    return `resubmit-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  }
}

async function submitPromotion(): Promise<void> {
  const target = promotionTarget.value
  if (!target || promotionSubmitting.value) return
  promotionSubmitting.value = true
  const token = target.approvalToken || newPromotionToken()
  try {
    const response = await apiCall<unknown>(
      client => client.post(trainingEndpoints.modelVersions.transitionStage(target.version.id), {
        to_stage: target.toStage,
        approval_token: token,
        reason: promotionDialogReason.value.trim() || undefined,
        expected_updated_at: target.version.updated_at,
      }),
      { silent: true },
    )
    const outcome = classifyTransitionResponse(response)
    showPromotionDialog.value = false
    if (outcome === 'promotion-unavailable') {
      showWarning(t('training_core.modelRegistry.errors.approvalUnavailable'))
    } else if (outcome === 'promotion-expired') {
      showWarning(t('training_core.modelRegistry.errors.approvalConflict'))
    } else if (outcome === 'promotion-already-rejected') {
      showWarning(t('training_core.modelRegistry.messages.promotionAlreadyRejected'))
    } else if (outcome === 'promotion-submitted') {
      showInfo(t('training_core.modelRegistry.messages.promotionSubmitted'))
    } else {
      showSuccess(t('training_core.modelRegistry.messages.stageUpdated'))
    }
    await loadPromotionRequests()
    if (selectedModel.value) await loadVersions(selectedModel.value.id)
    if (selectedModel.value) await load()
  } catch (error: unknown) {
    // 409：同一幂等键的既有请求已终态（rejected/expired）。
    // 保留对话框与已填原因，确认后携带新的 approval_token 重提。
    if (trainingApiErrorStatus(error) === 409) {
      promotionDialogConflict.value = trainingApiErrorCode(error) === 'training.model.approval_conflict'
        ? t('training_core.modelRegistry.errors.approvalConflict')
        : trainingApiErrorMessage(error, '') || promotionDialogConflict.value
      promotionTarget.value = { ...target, approvalToken: newPromotionToken() }
      return
    }
    showError(trainingApiErrorCode(error) === 'training.model.approval_unavailable'
      ? t('training_core.modelRegistry.errors.approvalUnavailable')
      : trainingApiErrorMessage(error, t('training_core.modelRegistry.errors.approveFailed')))
    showPromotionDialog.value = false
  } finally {
    promotionSubmitting.value = false
  }
}

function closePromotionDialog(): void {
  if (promotionSubmitting.value) return
  showPromotionDialog.value = false
}

async function saveSignature(payload: { inputs: ModelSignature['inputs']; outputs: ModelSignature['outputs']; params: Record<string, unknown> }): Promise<void> {
  if (!canWrite.value || !selectedVersion.value) return
  savingSignature.value = true
  try {
    const response = await apiCall<unknown>(client => client.post<unknown>(
      trainingEndpoints.modelSignature.set(selectedVersion.value!.id),
      { ...payload, ...(signature.value?.updated_at ? { expected_updated_at: signature.value.updated_at } : {}) },
    ))
    signature.value = parseModelSignature(response)
    showSuccess(t('training_core.modelRegistry.messages.signatureSaved'))
  } catch {
    showError(t('training_core.modelRegistry.errors.saveSignatureFailed'))
  } finally {
    savingSignature.value = false
  }
}

async function saveCard(payload: { body_md: string; risks: Array<Record<string, unknown>>; intended_use: Record<string, unknown>; limitations: Array<Record<string, unknown>> }): Promise<void> {
  if (!canWrite.value || !selectedVersion.value) return
  savingCard.value = true
  try {
    const response = await apiCall<unknown>(client => client.post<unknown>(
      trainingEndpoints.modelCard.set(selectedVersion.value!.id),
      { ...payload, ...(card.value?.updated_at ? { expected_updated_at: card.value.updated_at } : {}) },
    ))
    card.value = parseModelCard(response)
    showSuccess(t('training_core.modelRegistry.messages.cardSaved'))
  } catch {
    showError(t('training_core.modelRegistry.errors.saveCardFailed'))
  } finally {
    savingCard.value = false
  }
}

async function downloadVersion(version: ModelVersion): Promise<void> {
  try {
    const response = await apiCall<unknown>(client => client.post<unknown>(
      trainingEndpoints.modelVersions.downloadUrl(version.id),
      { expires_seconds: 600 },
    ), { silent: true })
    const download = parseDownloadUrlResponse(response)
    const url = await guardedDownload(response, download.download_url, 'model-versions', version.id)
    openArtifactDownload(response,url)
  } catch (error: unknown) {
    showError(trainingApiErrorMessage(error, t('training_core.modelRegistry.errors.downloadFailed')))
  }
}

async function deleteModel(model: RegisteredModel): Promise<void> {
  if (!canAdmin.value) return
  const approved = await confirm(t('training_core.modelRegistry.confirmDeleteTitle'), t('training_core.modelRegistry.confirmDelete'), 'error')
  if (!approved) return
  try {
    await apiCall(client => client.post(trainingEndpoints.models.delete(model.id), { expected_updated_at: model.updated_at }))
    if (selectedModel.value?.id === model.id) closeModel()
    await load()
    showSuccess(t('training_core.modelRegistry.messages.deleted'))
  } catch {
    showError(t('training_core.modelRegistry.errors.deleteFailed'))
  }
}

const aliasEditor = ref<{ modelId: string; original?: ModelAlias; name: string; versionId: string } | null>(null)
const savingAlias = ref(false)

function openAliasEditor(alias?: ModelAlias): void {
  if (!canWrite.value || !selectedModel.value || savingAlias.value) return
  aliasEditor.value = {
    modelId: selectedModel.value.id, original: alias, name: alias?.alias || '',
    versionId: alias?.version_id || selectedVersion.value?.id || versions.value[0]?.id || '',
  }
}

async function saveAlias(): Promise<void> {
  const editor = aliasEditor.value
  if (!editor || !canWrite.value || savingAlias.value || selectedModel.value?.id !== editor.modelId) return
  const name = editor.name.trim()
  if (!name || !versions.value.some(version => version.id === editor.versionId)) return
  savingAlias.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.modelAliases.set(editor.modelId), {
      alias: name, version_id: editor.versionId,
      ...(editor.original ? { expected_updated_at: editor.original.updated_at } : {}),
    }), { silent: true })
    aliasEditor.value = null
    if (selectedModel.value?.id === editor.modelId) await loadAliases()
  } catch (error: unknown) {
    showError(trainingApiErrorMessage(error, t('training_core.modelRegistry.saveAliasFailed', '保存别名失败，请刷新后重试')))
  } finally {
    savingAlias.value = false
  }
}

async function deleteAlias(alias: ModelAlias): Promise<void> {
  if (!canAdmin.value || !selectedModel.value) return
  const approved = await confirm(t('training_core.modelRegistry.confirmDeleteAliasTitle'), t('training_core.modelRegistry.confirmDeleteAlias'), 'warning')
  if (!approved) return
  try {
    await apiCall(client => client.post(trainingEndpoints.modelAliases.delete(selectedModel.value!.id, alias.alias), { expected_updated_at: alias.updated_at }))
    await loadAliases()
  } catch {
    showError(t('training_core.modelRegistry.errors.deleteAliasFailed'))
  }
}

const approvingPromotionId = ref<string | null>(null)
const challenge = shallowRef<{ request: PromotionRequest; approve: boolean } | null>(null)
const challengeToken = ref('')

function reviewChallenge(error: unknown, request: PromotionRequest, approve: boolean): boolean {
  const code = trainingApiErrorCode(error)
  if (code !== 'training.model.step_up_required' && code !== 'training.model.step_up_invalid') return false
  challengeToken.value = ''
  challenge.value = { request, approve }
  if (code === 'training.model.step_up_invalid') showError(t('training_core.modelRegistry.invalidOtp', '验证码无效，请重新输入'))
  return true
}

async function submitChallenge(): Promise<void> {
  const target = challenge.value
  const token = challengeToken.value.trim()
  if (!target || !token || approvingPromotionId.value || rejectPromotionSubmitting.value) return
  challengeToken.value = ''
  challenge.value = null
  if (target.approve) await approvePromotion(target.request, token)
  else if (rejectPromotionTarget.value?.request.id === target.request.id) await submitRejectPromotion(token)
}

async function approvePromotion(request: PromotionRequest, token = ''): Promise<void> {
  if (!canAdmin.value || approvingPromotionId.value || rejectPromotionSubmitting.value) return
  approvingPromotionId.value = request.id
  try {
    const approved = token || await confirm(t('training_core.modelRegistry.confirmApproveTitle'), t('training_core.modelRegistry.confirmApprove'), 'warning')
    if (!approved) return
    await apiCall(client => client.post(trainingEndpoints.promotionRequests.approve(request.id), {
      expected_updated_at: request.updated_at, ...(token ? { step_up_token: token, step_up_method: 'totp' } : {}),
    }), { silent: true })
    await loadPromotionRequests()
    if (selectedModel.value) await loadVersions(selectedModel.value.id)
    // 批准会改变模型版本阶段，主列表的 latest version 摘要必须同步刷新。
    await load()
    showSuccess(t('training_core.modelRegistry.messages.promotionApproved'))
  } catch (error: unknown) {
    if (!reviewChallenge(error, request, true)) await handlePromotionReviewError(error, 'approveFailed')
  } finally {
    approvingPromotionId.value = null
  }
}

async function handlePromotionReviewError(error: unknown, fallback: 'approveFailed' | 'rejectFailed'): Promise<void> {
  const code = trainingApiErrorCode(error)
  if (code === 'training.model.approval_pending') {
    showInfo(t('training_core.modelRegistry.messages.reviewRecorded'))
    showRejectPromotionDialog.value = false
    await loadPromotionRequests()
    return
  }
  const key = code === 'training.model.approval_conflict'
    ? 'approvalConflict'
    : code === 'training.model.approval_unavailable' ? 'approvalUnavailable' : fallback
  showError(t(`training_core.modelRegistry.errors.${key}`))
}

interface PromotionRejectTarget {
  request: PromotionRequest
}

const showRejectPromotionDialog = ref(false)
const rejectPromotionSubmitting = ref(false)
const rejectPromotionReason = ref('')
const rejectPromotionTarget = ref<PromotionRejectTarget | null>(null)

function openRejectPromotionDialog(request: PromotionRequest): void {
  if (approvingPromotionId.value || rejectPromotionSubmitting.value) return
  rejectPromotionTarget.value = { request }
  rejectPromotionReason.value = ''
  showRejectPromotionDialog.value = true
}

async function submitRejectPromotion(token = ''): Promise<void> {
  const target = rejectPromotionTarget.value
  if (!target || rejectPromotionSubmitting.value) return
  rejectPromotionSubmitting.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.promotionRequests.reject(target.request.id), {
      reason: rejectPromotionReason.value.trim(), expected_updated_at: target.request.updated_at,
      ...(token ? { step_up_token: token, step_up_method: 'totp' } : {}),
    }), { silent: true })
    showRejectPromotionDialog.value = false
    await loadPromotionRequests()
    if (selectedModel.value) await loadVersions(selectedModel.value.id)
    await load()
    showSuccess(t('training_core.modelRegistry.messages.promotionRejected'))
  } catch (error: unknown) {
    // 提交失败保留对话框与已填原因，便于用户直接重试。
    if (!reviewChallenge(error, target.request, false)) await handlePromotionReviewError(error, 'rejectFailed')
  } finally {
    rejectPromotionSubmitting.value = false
  }
}

function closeRejectPromotionDialog(): void {
  if (rejectPromotionSubmitting.value) return
  showRejectPromotionDialog.value = false
}

function stageLabel(stage: string): string {
  const knownStages = new Set(['none', 'dev', 'staging', 'prod', 'archived'])
  return knownStages.has(stage)
    ? t(`training_core.modelRegistry.stageOptions.${stage}`, stage)
    : t('training_core.modelRegistry.stageOptions.unknown', '未知阶段')
}

function promotionStateLabel(state: string): string {
  const knownStates = new Set(['pending', 'approved', 'rejected', 'expired', 'unavailable'])
  return knownStates.has(state)
    ? t(`training_core.modelRegistry.promotionStates.${state}`, state)
    : t('training_core.modelRegistry.promotionStates.unknown', '未知审批状态')
}

function formatTime(value?: string | null): string {
  if (!value) return t('training_core.common.unset')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? t('training_core.common.unset') : date.toLocaleString()
}

onMounted(() => {
  updateMobileDetailViewport()
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    detailDialogQuery = window.matchMedia('(max-width: 959px)')
    detailDialogQuery.addEventListener('change', handleMobileDetailViewportChange)
  }
  void loadProjectContext()
  void load()
  void loadPromotionRequests()
})

watch(
  () => [queryValue(route.query.modelId), queryValue(route.query.versionId)],
  () => {
    if (items.value.length) void applyRouteSelection()
  },
)

onBeforeUnmount(() => {
  detailDialogQuery?.removeEventListener('change', handleMobileDetailViewportChange)
})
</script>

<template>
  <v-container fluid class="training-model-registry pa-0">
    <header class="training-model-registry__header mb-4">
      <p class="training-model-registry__breadcrumb mb-2">
        {{ t('training_core.modelRegistry.breadcrumbRoot') }}
        <span aria-hidden="true"> / </span>
        {{ projectName || t('training_core.modelRegistry.breadcrumbProjectFallback') }}
        <span aria-hidden="true"> / </span>
        {{ t('training_core.modelRegistry.breadcrumbCurrent') }}
      </p>
      <div class="d-flex align-start align-md-center ga-3">
        <div class="min-width-0">
          <h1 class="training-model-registry__title mb-1">
            <span class="training-model-registry__title-wide">{{ t('training_core.modelRegistry.title') }}</span>
            <span class="training-model-registry__title-tablet">{{ t('training_core.modelRegistry.titleTablet') }}</span>
          </h1>
        </div>
        <v-spacer />
        <div class="training-model-registry__header-actions d-flex align-center ga-2">
          <v-btn v-if="canWrite" color="primary" variant="flat" size="small" rounded="lg" prepend-icon="mdi-plus" :aria-label="t('training_core.modelRegistry.create')" :title="t('training_core.modelRegistry.create')" @click="showCreate = true">{{ t('training_core.modelRegistry.create') }}</v-btn>
          <v-btn class="training-model-registry__refresh" color="default" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-refresh" :loading="loading" :aria-label="t('training_core.common.actions.refresh')" :title="t('training_core.common.actions.refresh')" @click="load">{{ t('training_core.common.actions.refresh') }}</v-btn>
        </div>
      </div>
    </header>

    <div class="training-model-registry__workspace">
      <section class="training-model-registry__list-pane">
        <ModelRegistryList
          :items="items"
          :loading="loading"
          :load-error="loadError"
          :can-admin="canAdmin"
          :selected-id="selectedModel?.id || null"
          :hide-selected-mobile="false"
          @select="openModel"
          @delete="deleteModel"
          @retry="load"
        />
      </section>
    </div>

    <v-dialog v-model="detailDialogOpen" :fullscreen="fullScreenDetailDialog" max-width="1160" scrollable class="training-model-registry__detail-dialog">
      <v-card v-if="selectedModel" class="training-model-registry__detail-card">
        <v-alert v-if="versionsError" type="error" variant="tonal" density="compact" class="ma-4 mb-0">
          <div>{{ versionsError }}</div>
          <v-btn data-test="retry-model-details" size="small" variant="text" class="mt-2" :loading="loadingVersions" @click="retryModelDetails">{{ t('training_core.common.actions.retry') }}</v-btn>
        </v-alert>
        <v-alert v-if="versionDetailError" type="error" variant="tonal" density="compact" class="ma-4 mb-0">
          <div>{{ versionDetailError }}</div>
          <v-btn data-test="retry-version-detail" size="small" variant="text" class="mt-2" :loading="loadingVersionDetail" @click="retryVersionDetails">{{ t('training_core.common.actions.retry') }}</v-btn>
        </v-alert>
        <v-alert v-if="aliasesError" type="error" variant="tonal" density="compact" class="ma-4 mb-0">
          <div>{{ aliasesError }}</div>
          <v-btn data-test="retry-aliases" size="small" variant="text" class="mt-2" @click="loadAliases">{{ t('training_core.common.actions.retry') }}</v-btn>
        </v-alert>
        <ModelRegistryDetailPanel
          :model="selectedModel"
          :versions="versions"
          :aliases="aliases"
          :promotion-requests="promotionRequests"
          :selected-version="selectedVersion"
          :signature="signature"
          :card="card"
          :loading-versions="loadingVersions"
          :loading-version-detail="loadingVersionDetail"
          :saving-signature="savingSignature"
          :saving-card="savingCard"
          :can-write="canWrite"
          :can-admin="canAdmin"
          @close="closeModel"
          @delete-model="deleteModel"
          @create-version="openCreateVersionDialog"
          @load-aliases="loadAliases"
          @select-version="selectVersion"
          @transition-stage="transitionStage"
          @download-version="downloadVersion"
          @delete-alias="deleteAlias"
          @edit-alias="openAliasEditor"
          @save-signature="saveSignature"
          @save-card="saveCard"
        />
      </v-card>
    </v-dialog>

    <v-card v-if="!selectedModel && (promotionError || promotionRequests.length)" variant="outlined" class="mt-4 training-model-registry__promotions">
      <v-card-title class="d-flex align-center text-subtitle-1">
        {{ t('training_core.modelRegistry.promotionRequests') }}
        <v-spacer />
        <v-btn icon="mdi-refresh" variant="text" size="small" :loading="loadingPromotions" :aria-label="t('training_core.common.actions.refresh')" @click="loadPromotionRequests" />
      </v-card-title>
      <v-card-text>
        <v-alert v-if="promotionError" type="error" variant="tonal" density="compact" class="mb-3">
          <div>{{ promotionError }}</div>
          <v-btn data-test="retry-promotions" size="small" variant="text" class="mt-2" :loading="loadingPromotions" @click="loadPromotionRequests">{{ t('training_core.common.actions.retry') }}</v-btn>
        </v-alert>
        <v-data-table v-if="!promotionError" :items="promotionRequests" :loading="loadingPromotions" :items-per-page="10" density="comfortable">
          <template #headers>
            <tr>
              <th>{{ t('training_core.modelRegistry.transition') }}</th>
              <th>{{ t('training_core.modelRegistry.reason') }}</th>
              <th>{{ t('training_core.modelRegistry.createdAt') }}</th>
              <th>{{ t('training_core.modelRegistry.status') }}</th>
              <th class="text-end">{{ t('training_core.common.actions.actions') }}</th>
            </tr>
          </template>
          <template #item="{ item }">
            <tr>
              <td><v-chip size="small" variant="tonal">{{ stageLabel(item.from_stage) }} → {{ stageLabel(item.to_stage) }}</v-chip></td>
              <td class="text-medium-emphasis text-truncate training-model-registry__reason">{{ item.reason || t('training_core.common.unset') }}</td>
              <td class="text-medium-emphasis">{{ formatTime(item.created_at) }}</td>
              <td><v-chip size="small" :color="item.state === 'pending' ? 'warning' : item.state === 'approved' ? 'success' : 'error'" variant="tonal">{{ promotionStateLabel(item.state) }}</v-chip></td>
              <td class="text-end">
                <template v-if="canAdmin && item.state === 'pending'">
                  <v-btn size="small" color="success" variant="text" :loading="approvingPromotionId === item.id" :disabled="approvingPromotionId !== null || rejectPromotionSubmitting" data-test="approve-promotion" @click="approvePromotion(item)">{{ t('training_core.modelRegistry.approve') }}</v-btn>
                  <v-btn size="small" color="error" variant="text" :disabled="approvingPromotionId !== null || rejectPromotionSubmitting" data-test="reject-promotion" @click="openRejectPromotionDialog(item)">{{ t('training_core.modelRegistry.reject') }}</v-btn>
                </template>
                <span v-else class="text-medium-emphasis">{{ t('training_core.modelRegistry.noActions') }}</span>
              </td>
            </tr>
          </template>
          <template #no-data>
            <div class="text-center text-medium-emphasis py-6">{{ t('training_core.modelRegistry.noPromotionRequests') }}</div>
          </template>
        </v-data-table>
      </v-card-text>
    </v-card>

    <v-dialog v-model="showCreate" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_core.modelRegistry.createTitle') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="formError" type="error" variant="tonal" density="compact" class="mb-3">{{ formError }}</v-alert>
          <v-text-field v-model="createForm.name" :label="t('training_core.modelRegistry.formName')" :rules="[value => Boolean(String(value || '').trim()) || t('training_core.modelRegistry.validation.nameRequired')]" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          <v-textarea v-model="createForm.description" :label="t('training_core.modelRegistry.formDescription')" variant="outlined" density="comfortable" hide-details="auto" rows="3" class="mb-3" />
          <v-radio-group v-model="createForm.visibility" :label="t('training_core.modelRegistry.visibility')" hide-details>
            <v-radio value="project" :label="t('training_core.modelRegistry.visibilityOptions.project')" />
            <v-radio value="private" :label="t('training_core.modelRegistry.visibilityOptions.private')" />
          </v-radio-group>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="showCreate = false">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" variant="flat" :loading="creating" @click="create">{{ t('training_core.modelRegistry.create') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="showCreateVersion" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_core.modelRegistry.createVersionTitle') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="formError" type="error" variant="tonal" density="compact" class="mb-3">{{ formError }}</v-alert>
          <v-textarea v-model="versionForm.description" :label="t('training_core.modelRegistry.formVersionDesc')" variant="outlined" density="comfortable" hide-details="auto" rows="3" />
          <v-divider class="my-4" />
          <div class="text-subtitle-2 mb-2">{{ t('training_core.modelRegistry.sourceSection') }}</div>
          <v-alert v-if="sourceLoadError" type="warning" variant="tonal" density="compact" class="mb-3">{{ sourceLoadError }}</v-alert>
          <v-select
            v-model="versionForm.jobId"
            :items="sourceJobOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.modelRegistry.sourceJob')"
            :placeholder="t('training_core.modelRegistry.sourceOptional')"
            :loading="sourceLoading"
            clearable
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            class="mb-3"
            @update:model-value="handleSourceJobChange"
          />
          <v-select
            v-model="versionForm.runId"
            :items="sourceRunOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.modelRegistry.sourceRun')"
            :placeholder="t('training_core.modelRegistry.sourceOptional')"
            :loading="sourceLoading"
            clearable
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            class="mb-3"
            @update:model-value="handleSourceRunChange"
          />
          <v-select
            v-model="versionForm.artifactId"
            :items="sourceArtifactOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.modelRegistry.sourceArtifact')"
            :placeholder="versionForm.jobId ? t('training_core.modelRegistry.sourceOptional') : t('training_core.modelRegistry.sourceArtifactNeedsJob')"
            :loading="sourceArtifactsLoading"
            :disabled="!versionForm.jobId"
            clearable
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            class="mb-3"
          />
          <v-alert v-if="selectedSourceJob" type="info" variant="tonal" density="compact" class="mt-1">
            <div>{{ t('training_core.modelRegistry.sourcePreview') }}</div>
            <div class="text-caption mt-1">
              {{ selectedSourceJob.env_preset_version_label || t('training_core.modelRegistry.sourceNotBound') }} ·
              {{ selectedSourceJob.dataset_version_labels.join(', ') || t('training_core.modelRegistry.sourceNotBound') }}
            </div>
          </v-alert>
          <v-alert v-else type="info" variant="tonal" density="compact" class="mt-1">{{ t('training_core.modelRegistry.versionSourceHint') }}</v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="showCreateVersion = false">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" variant="flat" :loading="creatingVersion" data-test="create-version-dialog-submit" @click="createVersion">{{ t('training_core.common.actions.confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="showPromotionDialog" max-width="520" persistent>
      <v-card>
        <v-card-title data-test="promotion-dialog-title">{{ t('training_core.modelRegistry.confirmPromotionTitle') }}</v-card-title>
        <v-card-text>
          <div class="text-body-2 mb-3">
            {{ promotionTarget ? stageLabel(promotionTarget.version.stage) : '' }} → {{ promotionTarget ? stageLabel(promotionTarget.toStage) : '' }}
          </div>
          <div class="text-body-2 text-medium-emphasis mb-3">{{ promotionNeedsApproval ? t('training_core.modelRegistry.confirmPromotion') : t('training_core.modelRegistry.confirmDirectTransition') }}</div>
          <v-alert v-if="promotionDialogConflict" type="warning" variant="tonal" density="compact" class="mb-3">
            <div class="text-subtitle-2 font-weight-medium">{{ t('training_core.modelRegistry.promotionConflictTitle') }}</div>
            <div class="text-body-2 mt-1">{{ promotionDialogConflict }}</div>
          </v-alert>
          <v-textarea v-model="promotionDialogReason" :label="t('training_core.modelRegistry.promotionReason')" :placeholder="t('training_core.modelRegistry.promotionReasonPlaceholder')" variant="outlined" density="comfortable" hide-details="auto" rows="3" autofocus />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="promotionSubmitting" data-test="promotion-dialog-cancel" @click="closePromotionDialog">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" variant="flat" :loading="promotionSubmitting" data-test="promotion-dialog-submit" @click="submitPromotion">{{ promotionDialogConflict ? t('training_core.modelRegistry.promotionResubmit') : t('training_core.common.actions.confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog
      :model-value="Boolean(aliasEditor)"
      max-width="480"
      persistent
      @update:model-value="val => { if (!val && !savingAlias) aliasEditor = null }"
    >
      <v-card v-if="aliasEditor">
        <v-card-title>{{ t('training_core.modelRegistry.aliases') }}</v-card-title>
        <v-card-text>
          <v-text-field v-model="aliasEditor.name" :readonly="!!aliasEditor.original" :label="t('training_core.modelRegistry.aliasName', '别名')" />
          <v-select v-model="aliasEditor.versionId" :items="versions.map(v => ({ title: 'v' + v.version, value: v.id }))" :label="t('training_core.modelRegistry.aliasVersion', '指向版本')" />
        </v-card-text>
        <v-card-actions>
          <v-btn :disabled="savingAlias" @click="aliasEditor = null">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" :loading="savingAlias" :disabled="!aliasEditor.name.trim() || !aliasEditor.versionId" @click="saveAlias">{{ t('training_core.common.actions.save', '保存') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="showRejectPromotionDialog" max-width="520" persistent>
      <v-card>
        <v-card-title data-test="reject-promotion-dialog-title">{{ t('training_core.modelRegistry.confirmRejectTitle') }}</v-card-title>
        <v-card-text>
          <div class="text-body-2 text-medium-emphasis mb-3">{{ t('training_core.modelRegistry.confirmReject') }}</div>
          <v-textarea v-model="rejectPromotionReason" :label="t('training_core.modelRegistry.promotionReason')" :placeholder="t('training_core.modelRegistry.promotionReasonPlaceholder')" variant="outlined" density="comfortable" hide-details="auto" rows="3" autofocus />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="rejectPromotionSubmitting" data-test="reject-promotion-dialog-cancel" @click="closeRejectPromotionDialog">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="error" variant="flat" :loading="rejectPromotionSubmitting" data-test="reject-promotion-dialog-submit" @click="submitRejectPromotion()">{{ t('training_core.modelRegistry.confirmReject') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog
      :model-value="Boolean(challenge)"
      max-width="420"
      persistent
      @update:model-value="val => { if (!val) { challenge = null; challengeToken = '' } }"
    >
      <v-card v-if="challenge">
        <v-card-title>{{ t('training_core.modelRegistry.stepUp', '二次验证') }}</v-card-title>
        <v-card-text>
          <v-text-field v-model="challengeToken" autocomplete="one-time-code" inputmode="numeric" type="password" autofocus :label="t('training_core.modelRegistry.otp', '动态验证码')" @keyup.enter="submitChallenge" />
        </v-card-text>
        <v-card-actions>
          <v-btn @click="challenge = null; challengeToken = ''">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" :disabled="!challengeToken.trim()" data-test="promotion-step-up-submit" @click="submitChallenge">{{ t('training_core.common.actions.confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<style scoped>
.training-model-registry {
  min-width: 0;
}

.training-model-registry :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-model-registry__header {
  flex-wrap: wrap;
}

.training-model-registry__breadcrumb {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: .875rem;
}

.training-model-registry__title {
  color: rgb(var(--v-theme-on-surface));
  font-size: 18px;
  font-weight: 700;
  letter-spacing: 0;
  line-height: 1.35;
}

.training-model-registry__title-tablet {
  display: none;
}

.training-model-registry__promotions {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-model-registry__workspace {
  min-width: 0;
}

.training-model-registry__list-pane {
  min-width: 0;
}

.training-model-registry__list-pane > :deep(.v-card) {
  height: 100%;
}

.training-model-registry__detail-card {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-model-registry__reason {
  max-width: 280px;
}

.training-model-registry__inline-detail {
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

@media (max-width: 959px) {

  .training-model-registry__breadcrumb {
    margin-bottom: 18px !important;
  }

  .training-model-registry__header {
    margin-bottom: 32px !important;
  }

  .training-model-registry__header > .d-flex {
    align-items: center !important;
    min-height: 62px;
  }

  .training-model-registry__title {
    font-size: 2.5rem;
    line-height: 1.2;
  }

  .training-model-registry__refresh {
    display: none !important;
  }

  .training-model-registry__header-actions {
    width: auto;
  }

  .training-model-registry__header-actions .v-btn {
    min-width: 199px;
    height: 62px;
    padding-inline: 22px;
    font-size: 1.25rem;
  }

  .training-model-registry__list-pane > :deep(.v-card > .v-card-text) {
    padding: 0 !important;
  }

  .training-model-registry__promotions :deep(.v-data-table__wrapper) {
    overflow-x: auto;
  }
}

@media (min-width: 960px) and (max-width: 1279px) {

  .training-model-registry__breadcrumb,
  .training-model-registry__refresh {
    display: none !important;
  }

  .training-model-registry__header {
    margin-bottom: 24px !important;
  }

  .training-model-registry__title-wide {
    display: none;
  }

  .training-model-registry__title-tablet {
    display: inline;
  }

  .training-model-registry__title {
    font-size: 2rem;
    line-height: 1.2;
  }

  .training-model-registry__header > .d-flex {
    min-height: 48px;
    align-items: center !important;
  }

  .training-model-registry__header-actions .v-btn:not(.training-model-registry__refresh) {
    min-width: 132px;
    height: 48px;
  }

}

@media (max-width: 599px) {
  /* 移动端（P14 手机稿）列表容器去壳，模型项各自成卡；600–959px 平板稿仍保留列表卡底色与搜索栏。 */
  .training-model-registry__list-pane > :deep(.v-card) {
    border: 0 !important;
    box-shadow: none !important;
    background: transparent !important;
  }

  .training-model-registry__list-pane :deep(.model-registry-list__toolbar) {
    display: none !important;
  }

  .training-model-registry__header > .d-flex {
    gap: 8px !important;
  }

  .training-model-registry__title {
    font-size: 2.1rem;
    line-height: 1.2;
    white-space: nowrap;
  }

  .training-model-registry__header-actions .v-btn {
    min-width: 174px;
    height: 56px;
    padding-inline: 16px;
    font-size: 1.1rem;
  }
}
</style>
