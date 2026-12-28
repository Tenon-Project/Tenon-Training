<script setup lang="ts">
import { computed, inject, onMounted, reactive, ref, watch } from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'
import { useWorkspaceApi, workspaceErrorMessage, workspaceErrorStatus } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'
import {
  parseExtensionSources,
  parseInferenceProviders,
  parseInferenceSessions,
  parseInferenceUsage,
  parsePlatformCredential,
  parsePlatformCredentials,
  parsePoolMembers,
  parseUserCredentials,
  type ExtensionSource,
  type InferenceProvider,
  type InferenceSession,
  type InferenceUsage,
  type PlatformCredential,
  type PoolMember,
  type UserCredential,
} from './composables/inferenceGovernanceParsers.ts'
import WorkspaceInferenceSource from './components/WorkspaceAiGovernance/WorkspaceInferenceSource.vue'
import { workspaceUuid } from './composables/workspaceUuid.ts'
import WorkspaceProviderForm, { type ProviderFormSubmitPayload } from './components/WorkspaceAiGovernance/WorkspaceProviderForm.vue'
import WorkspaceAiGovernanceMobileLists, { type GovernanceSectionTab } from './components/WorkspaceAiGovernance/WorkspaceAiGovernanceMobileLists.vue'

class GovernanceResponseError extends Error {
  constructor() {
    super('governance response is invalid')
    this.name = 'GovernanceResponseError'
  }
}

const VALID_TABS: readonly GovernanceSectionTab[] = ['providers', 'personal', 'extensions', 'usage']

const route = inject(routeLocationKey, null)
const router = inject(routerKey, null)
const sourceProjectId = computed(() => workspaceUuid(route?.query?.projectId))
const sourceRepositoryId = computed(() => workspaceUuid(route?.query?.repositoryId))
const { apiCall, hasPermission, loading, notify } = useWorkspaceApi()
const { t } = useWorkspaceI18n()

const providers = ref<InferenceProvider[]>([])
const platformCredentials = ref<PlatformCredential[]>([])
const poolMembers = ref<PoolMember[]>([])
const userCredentials = ref<UserCredential[]>([])
const sessions = ref<InferenceSession[]>([])
const usage = ref<InferenceUsage[]>([])
const extensionSources = ref<ExtensionSource[]>([])
const loadError = ref('')
const poolLoading = ref(false)
const saving = ref(false)

const canUse = computed(() => hasPermission('plugin.training-workspace.workspace.inference.use'))
const canManage = computed(() => hasPermission('plugin.training-workspace.workspace.inference.manage'))
const canManageExtensions = computed(() => hasPermission('plugin.training-workspace.workspace.extension.manage'))
const busy = computed(() => loading.value > 0 || saving.value)

const availableTabs = computed<GovernanceSectionTab[]>(() => {
  const result: GovernanceSectionTab[] = []
  if (canManage.value) result.push('providers')
  if (canUse.value) result.push('personal')
  if (canManageExtensions.value || canManage.value) result.push('extensions')
  if (canManage.value) result.push('usage')
  return result
})

function resolveInitialTab(): GovernanceSectionTab {
  const queryTab = typeof route?.query?.tab === 'string' ? route.query.tab : ''
  if (VALID_TABS.includes(queryTab as GovernanceSectionTab) && availableTabs.value.includes(queryTab as GovernanceSectionTab)) {
    return queryTab as GovernanceSectionTab
  }
  return availableTabs.value[0] ?? 'personal'
}

const activeTab = ref<GovernanceSectionTab>(resolveInitialTab())

watch(availableTabs, tabs => {
  if (tabs.length && !tabs.includes(activeTab.value)) {
    activeTab.value = tabs[0]
  }
})

watch(activeTab, tab => {
  if (!router || !route || typeof route.query?.tab === 'string' && route.query.tab === tab) return
  void router.replace({ query: { ...route.query, tab } })
})

const providerDialogOpen = ref(false)
const editingProvider = ref<InferenceProvider | null>(null)
const byokDialogOpen = ref(false)
const byokSubmitted = ref(false)
const byok = ref({ providerId: '', apiKey: '' })
const revokeConfirmTarget = ref<UserCredential | null>(null)

const selectedPoolProviderId = ref('')
const platformKeyDialogOpen = ref(false)
const platformKeySubmitted = ref(false)
const platformAdvancedOpen = ref<number[]>([])
const platformCredential = reactive({
  providerId: '',
  apiKey: '',
  joinAfterSave: true,
  maxConcurrency: 4,
  priority: 100,
  rpmLimit: 0,
  tpmLimit: 0,
})

const poolBindDialogOpen = ref(false)
const poolBindSubmitted = ref(false)
const poolBindAdvancedOpen = ref<number[]>([])
const pool = reactive({
  providerId: '',
  credentialId: '',
  maxConcurrency: 4,
  priority: 100,
  rpmLimit: 0,
  tpmLimit: 0,
})

const activeProviders = computed(() => providers.value.filter(item => item.state === 'active'))
const disabledProviderCount = computed(() => providers.value.filter(item => item.state !== 'active').length)
const providerOptions = computed(() => activeProviders.value.map(item => ({ title: item.name, value: item.id })))
const allProviderOptions = computed(() => providers.value.map(item => ({
  title: item.state === 'active' ? item.name : `${item.name} (${governanceStateLabel(item.state)})`,
  value: item.id,
})))
const selectedPoolProvider = computed(() =>
  providers.value.find(item => item.id === selectedPoolProviderId.value) ?? null,
)

const poolCredentialIdSet = computed(() => new Set(poolMembers.value.map(item => item.credential_id)))
const selectedProviderCredentials = computed(() => {
  const providerId = selectedPoolProviderId.value
  return providerId
    ? platformCredentials.value.filter(item => item.provider_id === providerId)
    : platformCredentials.value
})
const platformCredentialOptions = computed(() => platformCredentials.value
  .filter(item => item.state === 'active' && (!pool.providerId || item.provider_id === pool.providerId))
  .map((item, index) => ({ title: `${credentialLabel(index)} · ${providerLabel(item.provider_id)}`, value: item.id })))

const totalPoolConcurrency = computed(() =>
  poolMembers.value.filter(item => item.state === 'active').reduce((sum, item) => sum + item.max_concurrency, 0),
)
const activeSessionsCount = computed(() => sessions.value.filter(item => item.state === 'active').length)
const totalInputTokens = computed(() => usage.value.reduce((sum, item) => sum + item.input_tokens, 0))
const totalOutputTokens = computed(() => usage.value.reduce((sum, item) => sum + item.output_tokens, 0))

function providerLabel(providerId: string): string {
  return providers.value.find(item => item.id === providerId)?.name
    || t('training_workspace.governance.unknownProvider', '已登记提供方')
}

function providerProtocol(providerId: string): string {
  return providers.value.find(item => item.id === providerId)?.protocol ?? ''
}

function governanceStateLabel(state: string): string {
  const fallback = ({
    active: '已启用',
    disabled: '已停用',
    revoked: '已撤销',
    pending: '处理中',
    queued: '排队中',
    failed: '失败',
    closed: '已关闭',
  } as Record<string, string>)[state]
  return fallback
    ? t(`training_workspace.governance.status.${state}`, fallback)
    : t('training_workspace.governance.status.unknown', '未知状态')
}

function stateColor(state: string): string {
  if (state === 'active') return 'success'
  if (state === 'disabled' || state === 'pending' || state === 'queued') return 'warning'
  if (state === 'revoked' || state === 'failed') return 'error'
  return 'default'
}

function protocolLabel(protocol: string): string {
  const protocolMap = {
    openai_chat: { key: 'openaiChat', fallback: 'OpenAI Chat' },
    openai_responses: { key: 'openaiResponses', fallback: 'OpenAI Responses' },
    anthropic_messages: { key: 'anthropicMessages', fallback: 'Anthropic Messages' },
  } as Record<string, { key: string; fallback: string }>
  const entry = protocolMap[protocol]
  return entry
    ? t(`training_workspace.governance.protocols.${entry.key}`, entry.fallback)
    : t('training_workspace.governance.protocols.unknown', '支持协议')
}

function credentialSourceLabel(source: string): string {
  const sourceMap = {
    platform: { key: 'platform', fallback: '公司模型池' },
    user: { key: 'user', fallback: '个人凭据' },
  } as Record<string, { key: string; fallback: string }>
  const entry = sourceMap[source]
  return entry
    ? t(`training_workspace.governance.credentialSources.${entry.key}`, entry.fallback)
    : t('training_workspace.governance.credentialSources.unknown', '平台凭据')
}

function credentialLabel(index: number): string {
  return t('training_workspace.governance.credentialReference', '平台凭据 {index}', { index: index + 1 })
}

function credentialDisplayLabel(credentialId: string): string {
  const index = platformCredentials.value.findIndex(item => item.id === credentialId)
  return credentialLabel(index >= 0 ? index : 0)
}

function isValidApiKey(value: string): boolean {
  return value.length >= 8 && value.length <= 2048 && value === value.trim()
}

const byokProviderError = computed(() =>
  byokSubmitted.value && !byok.value.providerId
    ? t('training_workspace.governance.validation.providerRequired', '请选择模型提供方')
    : '',
)

const byokKeyError = computed(() =>
  byokSubmitted.value && !isValidApiKey(byok.value.apiKey)
    ? t('training_workspace.governance.validation.apiKeyFormat', 'API Key 至少需要 8 个字符，且首尾不能有空格')
    : '',
)

const platformProviderError = computed(() =>
  platformKeySubmitted.value && !platformCredential.providerId
    ? t('training_workspace.governance.validation.providerRequired', '请选择模型提供方')
    : '',
)

const platformKeyError = computed(() =>
  platformKeySubmitted.value && !isValidApiKey(platformCredential.apiKey)
    ? t('training_workspace.governance.validation.apiKeyFormat', 'API Key 至少需要 8 个字符，且首尾不能有空格')
    : '',
)

const platformConcurrencyError = computed(() =>
  platformKeySubmitted.value
    && platformCredential.joinAfterSave
    && (!Number.isInteger(platformCredential.maxConcurrency) || platformCredential.maxConcurrency < 1)
    ? t('training_workspace.governance.validation.positiveInt', '请输入大于 0 的整数')
    : '',
)

const poolBindCredentialError = computed(() =>
  poolBindSubmitted.value && !pool.credentialId
    ? t('training_workspace.governance.validation.credentialRequired', '请选择公司凭据')
    : '',
)

const poolBindConcurrencyError = computed(() =>
  poolBindSubmitted.value && (!Number.isInteger(pool.maxConcurrency) || pool.maxConcurrency < 1)
    ? t('training_workspace.governance.validation.positiveInt', '请输入大于 0 的整数')
    : '',
)

function idempotency(prefix: string): string { return `${prefix}:${crypto.randomUUID()}` }

function governanceErrorMessage(error: unknown, fallbackKey: string, fallback: string): string {
  if (error instanceof GovernanceResponseError) return t('training_workspace.governance.invalidResponse', '配置数据响应无效，请重试')
  const fallbackMessage = t(fallbackKey, fallback)
  const message = workspaceErrorMessage(error, fallbackMessage)
  const status = workspaceErrorStatus(error)
  return status !== null && status >= 500 ? fallbackMessage : message
}

async function loadPoolMembersForProvider(providerId: string): Promise<void> {
  if (!canManage.value || !providerId) {
    poolMembers.value = []
    return
  }
  poolLoading.value = true
  try {
    const result = await apiCall<unknown>(
      client => client.get(workspaceEndpoints.inferenceProviderPoolMembers(providerId)),
      true,
    )
    const parsed = parsePoolMembers(result)
    if (parsed === null) throw new GovernanceResponseError()
    poolMembers.value = parsed
  } catch (error) {
    poolMembers.value = []
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '操作失败，请重试'), 'error')
  } finally {
    poolLoading.value = false
  }
}

watch(selectedPoolProviderId, (providerId, previous) => {
  if (providerId && providerId !== previous && canManage.value) {
    void loadPoolMembersForProvider(providerId)
  }
})

watch(() => pool.providerId, providerId => {
  if (!platformCredentials.value.some(item => item.id === pool.credentialId && item.provider_id === providerId)) {
    pool.credentialId = ''
  }
})

async function load(): Promise<void> {
  loadError.value = ''
  try {
    const [providerResult, userCredentialResult] = await Promise.all([
      apiCall<unknown>(client => client.get(workspaceEndpoints.inferenceProviders()), true),
      apiCall<unknown>(client => client.get(workspaceEndpoints.inferenceUserCredentials()), true),
    ])
    const nextProviders = parseInferenceProviders(providerResult)
    const nextUserCredentials = parseUserCredentials(userCredentialResult)
    if (nextProviders === null || nextUserCredentials === null) throw new GovernanceResponseError()

    let nextSessions: InferenceSession[] = []
    let nextUsage: InferenceUsage[] = []
    let nextPlatformCredentials: PlatformCredential[] = []
    if (canManage.value) {
      const [sessionResult, usageResult, credentialResult] = await Promise.all([
        apiCall<unknown>(client => client.get(workspaceEndpoints.inferenceSessions()), true),
        apiCall<unknown>(client => client.get(workspaceEndpoints.inferenceUsage()), true),
        apiCall<unknown>(client => client.get(workspaceEndpoints.inferencePlatformCredentials()), true),
      ])
      nextSessions = parseInferenceSessions(sessionResult) ?? (() => { throw new GovernanceResponseError() })()
      nextUsage = parseInferenceUsage(usageResult) ?? (() => { throw new GovernanceResponseError() })()
      nextPlatformCredentials = parsePlatformCredentials(credentialResult) ?? (() => { throw new GovernanceResponseError() })()
    }

    let nextExtensionSources: ExtensionSource[] = []
    if (canManageExtensions.value) {
      const sourceResult = await apiCall<unknown>(
        client => client.get(workspaceEndpoints.extensionSources()),
        true,
      )
      nextExtensionSources = parseExtensionSources(sourceResult) ?? (() => { throw new GovernanceResponseError() })()
    }

    providers.value = nextProviders
    userCredentials.value = nextUserCredentials
    sessions.value = nextSessions
    usage.value = nextUsage
    platformCredentials.value = nextPlatformCredentials
    extensionSources.value = nextExtensionSources

    const selectedExists = nextProviders.some(item => item.id === selectedPoolProviderId.value)
    if (!selectedExists) {
      selectedPoolProviderId.value = nextProviders.find(item => item.state === 'active')?.id ?? nextProviders[0]?.id ?? ''
    } else if (selectedPoolProviderId.value && canManage.value) {
      await loadPoolMembersForProvider(selectedPoolProviderId.value)
    }
  } catch (error) {
    loadError.value = governanceErrorMessage(
      error,
      'training_workspace.governance.loadError',
      '无法加载配置数据，请重试',
    )
  }
}

function openCreateProvider(): void {
  editingProvider.value = null
  providerDialogOpen.value = true
}

function openEditProvider(item: InferenceProvider): void {
  editingProvider.value = item
  providerDialogOpen.value = true
}

function focusProviderPool(item: InferenceProvider): void {
  selectedPoolProviderId.value = item.id
  if (typeof document !== 'undefined') {
    document.getElementById('workspace-ai-pool-section')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }
}

function openByokDialog(): void {
  byokSubmitted.value = false
  byok.value = {
    providerId: activeProviders.value.length === 1 ? activeProviders.value[0].id : byok.value.providerId,
    apiKey: '',
  }
  byokDialogOpen.value = true
}

function openPlatformKeyDialog(): void {
  platformKeySubmitted.value = false
  platformAdvancedOpen.value = []
  const preferredProvider = activeProviders.value.find(item => item.id === selectedPoolProviderId.value)?.id
    ?? activeProviders.value[0]?.id
    ?? ''
  platformCredential.providerId = preferredProvider
  platformCredential.apiKey = ''
  platformCredential.joinAfterSave = true
  platformCredential.maxConcurrency = 4
  platformCredential.priority = 100
  platformCredential.rpmLimit = 0
  platformCredential.tpmLimit = 0
  platformKeyDialogOpen.value = true
}

function openPoolBindDialog(credential?: PlatformCredential): void {
  poolBindSubmitted.value = false
  poolBindAdvancedOpen.value = []
  pool.providerId = credential?.provider_id
    ?? activeProviders.value.find(item => item.id === selectedPoolProviderId.value)?.id
    ?? activeProviders.value[0]?.id
    ?? ''
  pool.credentialId = credential?.id ?? ''
  pool.maxConcurrency = 4
  pool.priority = 100
  pool.rpmLimit = 0
  pool.tpmLimit = 0
  poolBindDialogOpen.value = true
}

async function handleProviderSubmit(payload: ProviderFormSubmitPayload): Promise<void> {
  saving.value = true
  try {
    if (payload.provider) {
      await apiCall(client => client.put(workspaceEndpoints.inferenceProvider(payload.provider!.id), {
        provider: payload.value,
        state: payload.provider!.state,
        expected_version: payload.provider!.config_revision,
      }))
      notify(t('training_workspace.governance.messages.providerUpdated', '模型提供方配置已更新'), 'success')
    } else {
      const created = await apiCall<unknown>(client => client.post(workspaceEndpoints.inferenceProviders(), {
        provider: payload.value,
        idempotency_key: idempotency('workspace-provider'),
      }))
      if (payload.activateAfterCreate && typeof created === 'object' && created !== null) {
        const record = created as { id?: unknown; config_revision?: unknown }
        if (typeof record.id === 'string' && typeof record.config_revision === 'number') {
          await apiCall(client => client.put(workspaceEndpoints.inferenceProvider(record.id as string), {
            provider: payload.value,
            state: 'active',
            expected_version: record.config_revision,
          }))
          notify(t('training_workspace.governance.messages.providerCreatedAndEnabled', '提供方已创建并启用，现可配置公司密钥与个人密钥'), 'success')
        } else {
          notify(t('training_workspace.governance.messages.providerCreated', '提供方已创建，请在审阅后启用'), 'success')
        }
      } else {
        notify(t('training_workspace.governance.messages.providerCreated', '提供方已创建，请在审阅后启用'), 'success')
      }
    }
    providerDialogOpen.value = false
    await load()
  } catch (error) {
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '提供方操作失败，请重试'), 'error')
  } finally {
    saving.value = false
  }
}

async function saveByok(): Promise<void> {
  byokSubmitted.value = true
  if (!byok.value.providerId || !isValidApiKey(byok.value.apiKey)) return
  saving.value = true
  try {
    await apiCall(client => client.post(workspaceEndpoints.inferenceUserCredentials(), {
      provider_id: byok.value.providerId,
      api_key: byok.value.apiKey,
      idempotency_key: idempotency('workspace-byok'),
    }))
    byok.value.apiKey = ''
    byokDialogOpen.value = false
    notify(t('training_workspace.governance.messages.byokSaved', '个人 API Key 已安全保存'), 'success')
    await load()
  } catch (error) {
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '个人凭据操作失败，请重试'), 'error')
  } finally {
    saving.value = false
  }
}

function requestRevokeByok(item: UserCredential): void {
  revokeConfirmTarget.value = item
}

async function confirmRevokeByok(): Promise<void> {
  const item = revokeConfirmTarget.value
  if (!item) return
  saving.value = true
  try {
    await apiCall(client => client.delete(workspaceEndpoints.inferenceUserCredential(item.id), {
      data: { expected_version: item.version },
    }))
    revokeConfirmTarget.value = null
    notify(t('training_workspace.governance.messages.byokRevoked', '个人 API Key 已撤销'), 'success')
    await load()
  } catch (error) {
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '个人凭据操作失败，请重试'), 'error')
  } finally {
    saving.value = false
  }
}

async function toggleProvider(item: InferenceProvider): Promise<void> {
  saving.value = true
  try {
    const next = item.state === 'active' ? 'disabled' : 'active'
    await apiCall(client => client.put(workspaceEndpoints.inferenceProvider(item.id), {
      provider: {
        name: item.name,
        protocol: item.protocol,
        base_url: item.base_url,
        egress_policy: item.egress_policy,
        timeout_seconds: item.timeout_seconds,
        max_concurrency: item.max_concurrency,
        max_request_bytes: item.max_request_bytes,
        max_response_bytes: item.max_response_bytes,
        max_stream_seconds: item.max_stream_seconds,
        models: item.models_json,
      },
      state: next,
      expected_version: item.config_revision,
    }))
    notify(
      next === 'active'
        ? t('training_workspace.governance.messages.providerEnabled', '公司模型已启用；下次工作区启动将自动配置')
        : t('training_workspace.governance.messages.providerDisabled', '公司模型已停用'),
      'success',
    )
    await load()
  } catch (error) {
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '提供方操作失败，请重试'), 'error')
  } finally {
    saving.value = false
  }
}

async function savePlatformCredential(): Promise<void> {
  platformKeySubmitted.value = true
  if (
    !platformCredential.providerId
    || !isValidApiKey(platformCredential.apiKey)
    || (platformCredential.joinAfterSave && (!Number.isInteger(platformCredential.maxConcurrency) || platformCredential.maxConcurrency < 1))
  ) {
    return
  }
  saving.value = true
  try {
    const saved = await apiCall<unknown>(client => client.post(workspaceEndpoints.inferencePlatformCredentials(), {
      provider_id: platformCredential.providerId,
      api_key: platformCredential.apiKey,
      idempotency_key: idempotency('workspace-platform-key'),
    }))
    platformCredential.apiKey = ''
    const parsedCredential = parsePlatformCredential(saved)
    if (platformCredential.joinAfterSave && parsedCredential) {
      await apiCall(client => client.post(workspaceEndpoints.inferencePoolMembers(), {
        provider_id: platformCredential.providerId,
        credential_id: parsedCredential.id,
        priority: Math.max(0, Math.trunc(platformCredential.priority)),
        max_concurrency: platformCredential.maxConcurrency,
        rpm_limit: Math.max(0, Math.trunc(platformCredential.rpmLimit)),
        tpm_limit: Math.max(0, Math.trunc(platformCredential.tpmLimit)),
        idempotency_key: idempotency('workspace-platform-pool'),
      }))
      notify(t('training_workspace.governance.messages.platformKeySavedAndPooled', '公司 API Key 已保存并加入并发池'), 'success')
    } else {
      notify(t('training_workspace.governance.messages.platformKeySaved', '公司 API Key 已安全保存'), 'success')
    }
    selectedPoolProviderId.value = platformCredential.providerId
    platformKeyDialogOpen.value = false
    await load()
  } catch (error) {
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '平台凭据操作失败，请重试'), 'error')
  } finally {
    saving.value = false
  }
}

async function addPoolMember(): Promise<void> {
  poolBindSubmitted.value = true
  if (!pool.providerId || !pool.credentialId || !Number.isInteger(pool.maxConcurrency) || pool.maxConcurrency < 1) return
  saving.value = true
  try {
    await apiCall(client => client.post(workspaceEndpoints.inferencePoolMembers(), {
      provider_id: pool.providerId,
      credential_id: pool.credentialId,
      priority: Math.max(0, Math.trunc(pool.priority)),
      max_concurrency: pool.maxConcurrency,
      rpm_limit: Math.max(0, Math.trunc(pool.rpmLimit)),
      tpm_limit: Math.max(0, Math.trunc(pool.tpmLimit)),
      idempotency_key: idempotency('workspace-platform-pool'),
    }))
    poolBindDialogOpen.value = false
    notify(t('training_workspace.governance.messages.poolMemberAdded', '公司凭据已加入统一模型池'), 'success')
    await loadPoolMembersForProvider(pool.providerId)
  } catch (error) {
    notify(governanceErrorMessage(error, 'training_workspace.governance.operationError', '模型池操作失败，请重试'), 'error')
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <v-container class="workspace-ai-governance" fluid>
    <header class="workspace-ai-governance__header">
      <div class="workspace-ai-governance__heading">
        <nav
          class="workspace-ai-governance__breadcrumb"
          :aria-label="t('training_workspace.governance.breadcrumbAria', '当前位置')"
        >
          <span>{{ t('training_workspace.governance.breadcrumbTraining', '训练') }}</span>
          <v-icon icon="mdi-chevron-right" size="16" />
          <span>{{ t('training_workspace.governance.breadcrumbWorkspace', '代码工作区') }}</span>
          <v-icon icon="mdi-chevron-right" size="16" />
          <span>{{ t('training_workspace.governance.breadcrumbGovernance', 'AI 与扩展配置') }}</span>
        </nav>
        <h1 class="workspace-ai-governance__title">
          {{ t('training_workspace.governance.title', 'AI 与扩展配置') }}
        </h1>
      </div>
      <div class="workspace-ai-governance__header-actions">
        <v-btn
          icon="mdi-refresh"
          variant="text"
          :aria-label="t('training_workspace.common.actions.refresh', '刷新')"
          :title="t('training_workspace.common.actions.refresh', '刷新')"
          :loading="busy"
          :disabled="busy"
          @click="load"
        />
        <v-btn
          v-if="canManage && activeTab === 'providers'"
          color="primary"
          variant="flat"
          prepend-icon="mdi-plus"
          :disabled="busy"
          data-testid="governance-create-provider-btn"
          @click="openCreateProvider"
        >
          {{ t('training_workspace.governance.provider.create', '新增提供方') }}
        </v-btn>
        <v-btn
          v-else-if="canUse && activeTab === 'personal'"
          color="primary"
          variant="flat"
          prepend-icon="mdi-plus"
          :disabled="busy || !activeProviders.length"
          data-testid="governance-add-byok-btn"
          @click="openByokDialog"
        >
          {{ t('training_workspace.governance.byok.add', '添加个人 API Key') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" class="mb-4">
      <div class="error-row">
        <span>{{ loadError }}</span>
        <v-btn
          size="small"
          variant="tonal"
          :loading="busy"
          :aria-label="t('training_workspace.governance.retry', '重试')"
          @click="load"
        >
          {{ t('training_workspace.governance.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>

    <v-alert v-if="!canManage && !canManageExtensions" type="info" variant="tonal" class="mb-4">
      {{ t('training_workspace.governance.nonAdminHint', '仅管理员可管理平台模型池、扩展源与全局用量；你可在此配置个人 API Key。') }}
    </v-alert>

    <WorkspaceInferenceSource
      v-if="canUse && sourceProjectId && sourceRepositoryId"
      :project-id="sourceProjectId" :repository-id="sourceRepositoryId"
      :providers="providers" :credentials="userCredentials" @saved="load"
    />

    <v-tabs
      v-if="availableTabs.length > 1"
      v-model="activeTab"
      color="primary"
      class="workspace-ai-governance__tabs mb-4"
      show-arrows
    >
      <v-tab v-if="canManage" value="providers" data-testid="governance-tab-providers">
        {{ t('training_workspace.governance.tabs.providers', '模型提供方与并发池') }}
      </v-tab>
      <v-tab v-if="canUse" value="personal" data-testid="governance-tab-personal">
        {{ t('training_workspace.governance.tabs.personal', '个人密钥 (BYOK)') }}
      </v-tab>
      <v-tab v-if="canManageExtensions || canManage" value="extensions" data-testid="governance-tab-extensions">
        {{ t('training_workspace.governance.tabs.extensions', '受信扩展源') }}
      </v-tab>
      <v-tab v-if="canManage" value="usage" data-testid="governance-tab-usage">
        {{ t('training_workspace.governance.tabs.usage', '会话与用量') }}
      </v-tab>
    </v-tabs>

    <v-window v-if="!loadError" v-model="activeTab" class="governance-desktop-window">
      <v-window-item v-if="canManage" value="providers" eager>
        <v-alert
          v-if="providers.length && !activeProviders.length"
          type="warning"
          variant="tonal"
          class="mb-4"
        >
          <div class="error-row">
            <span>
              {{ t('training_workspace.governance.provider.disabledNotice', '有 {count} 个模型提供方处于停用状态，启用后才会出现在密钥配置选项中。', { count: disabledProviderCount }) }}
            </span>
            <v-btn
              v-if="providers[0]"
              size="small"
              variant="tonal"
              color="warning"
              :disabled="busy"
              @click="toggleProvider(providers[0])"
            >
              {{ t('training_workspace.governance.provider.enableNow', '立即启用') }}
            </v-btn>
          </div>
        </v-alert>

        <v-card variant="outlined" class="governance-surface mb-4">
          <v-card-title class="governance-card-header">
            <span>{{ t('training_workspace.governance.provider.title', '默认模型提供方') }}</span>
            <v-chip v-if="providers.length" size="x-small" variant="tonal">
              {{ providers.length }}
            </v-chip>
          </v-card-title>
          <v-divider />

          <v-table v-if="providers.length" class="governance-desktop-table" density="comfortable">
            <thead>
              <tr>
                <th>{{ t('training_workspace.governance.table.name', '名称') }}</th>
                <th>{{ t('training_workspace.governance.table.protocol', '协议') }}</th>
                <th>{{ t('training_workspace.governance.table.baseUrl', '接入地址') }}</th>
                <th>{{ t('training_workspace.governance.table.models', '支持模型') }}</th>
                <th>{{ t('training_workspace.governance.table.concurrency', '并发') }}</th>
                <th>{{ t('training_workspace.governance.table.state', '状态') }}</th>
                <th class="text-right">{{ t('training_workspace.governance.table.actions', '操作') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in providers" :key="item.id">
                <td class="font-weight-medium">{{ item.name }}</td>
                <td>
                  <v-chip size="x-small" variant="outlined">{{ protocolLabel(item.protocol) }}</v-chip>
                </td>
                <td class="governance-url-cell" :title="item.base_url">{{ item.base_url }}</td>
                <td>
                  <div class="d-flex flex-wrap ga-1">
                    <v-chip
                      v-for="modelName in item.models_json.slice(0, 2)"
                      :key="modelName"
                      size="x-small"
                      variant="tonal"
                    >
                      {{ modelName }}
                    </v-chip>
                    <v-chip
                      v-if="item.models_json.length > 2"
                      size="x-small"
                      variant="text"
                      :title="item.models_json.join(', ')"
                    >
                      {{ t('training_workspace.governance.provider.moreModels', '+{count}', { count: item.models_json.length - 2 }) }}
                    </v-chip>
                  </div>
                </td>
                <td>{{ item.max_concurrency }}</td>
                <td>
                  <v-chip size="small" variant="tonal" :color="stateColor(item.state)">
                    {{ governanceStateLabel(item.state) }}
                  </v-chip>
                </td>
                <td class="text-right">
                  <div class="d-inline-flex align-center ga-1">
                    <v-btn size="small" variant="text" :disabled="busy" @click="openEditProvider(item)">
                      {{ t('training_workspace.governance.provider.edit', '编辑') }}
                    </v-btn>
                    <v-btn size="small" variant="text" color="primary" :disabled="busy" @click="focusProviderPool(item)">
                      {{ t('training_workspace.governance.provider.managePool', '并发池') }}
                    </v-btn>
                    <v-btn
                      size="small"
                      variant="text"
                      :color="item.state === 'active' ? 'warning' : 'success'"
                      :disabled="busy"
                      :aria-label="t('training_workspace.governance.provider.toggleFor', '切换 {provider} 状态', { provider: item.name })"
                      @click="toggleProvider(item)"
                    >
                      {{ item.state === 'active' ? t('training_workspace.governance.provider.disable', '停用') : t('training_workspace.governance.provider.enable', '启用') }}
                    </v-btn>
                  </div>
                </td>
              </tr>
            </tbody>
          </v-table>
          <div v-else class="governance-empty governance-desktop-table">
            <v-icon icon="mdi-robot-outline" size="36" class="text-medium-emphasis mb-2" />
            <div class="text-subtitle-2 font-weight-medium">
              {{ t('training_workspace.governance.provider.empty', '暂无已登记提供方') }}
            </div>
            <p class="text-body-2 text-medium-emphasis mt-1 mb-0">
              {{ t('training_workspace.governance.provider.emptyHint', '创建并启用模型提供方后，即可配置公司密钥池或个人 API Key。') }}
            </p>
          </div>
        </v-card>

        <v-card id="workspace-ai-pool-section" variant="outlined" class="governance-surface">
          <v-card-title class="governance-card-header governance-card-header--wrap">
            <div>
              <span>{{ t('training_workspace.governance.platform.title', '公司统一 API Key 与池') }}</span>
            </div>
            <div class="d-flex flex-wrap align-center ga-2">
              <v-select
                v-if="allProviderOptions.length"
                v-model="selectedPoolProviderId"
                :items="allProviderOptions"
                item-title="title"
                item-value="value"
                :return-object="false"
                :label="t('training_workspace.governance.platform.selectedProvider', '当前查看的提供方')"
                variant="outlined"
                density="compact"
                hide-details
                class="governance-pool-select"
              />
              <v-btn
                color="primary"
                variant="flat"
                prepend-icon="mdi-key-plus"
                :disabled="busy || !activeProviders.length"
                data-testid="governance-add-platform-key-btn"
                @click="openPlatformKeyDialog"
              >
                {{ t('training_workspace.governance.platform.addKeyAction', '添加公司 API Key') }}
              </v-btn>
            </div>
          </v-card-title>
          <v-divider />

          <v-card-text v-if="!providers.length" class="py-6 text-center">
            <p class="text-body-2 text-medium-emphasis mb-0">
              {{ t('training_workspace.governance.platform.selectProviderFirst', '请先在上方创建并启用至少一个模型提供方，再配置公司 API Key 与并发池。') }}
            </p>
          </v-card-text>

          <template v-else>
            <v-card-text class="pb-2">
              <v-alert
                v-if="selectedPoolProvider && selectedPoolProvider.state !== 'active'"
                type="info"
                variant="tonal"
                density="compact"
                class="mb-4"
              >
                <div class="error-row">
                  <span>{{ t('training_workspace.governance.platform.providerDisabledHint', '当前选中的提供方已停用，启用后才能为其添加密钥或并发池成员。') }}</span>
                  <v-btn size="small" variant="tonal" color="primary" :disabled="busy" @click="toggleProvider(selectedPoolProvider)">
                    {{ t('training_workspace.governance.provider.enableNow', '立即启用') }}
                  </v-btn>
                </div>
              </v-alert>

              <div class="d-flex align-center justify-space-between ga-2 mb-2">
                <h3 class="text-subtitle-2 font-weight-bold mb-0">
                  {{ t('training_workspace.governance.platform.poolMembersTitle', '并发池成员') }}
                </h3>
                <div class="d-flex align-center ga-2">
                  <v-chip size="x-small" variant="tonal" color="primary">
                    {{ t('training_workspace.governance.platform.poolMembersCount', '{count} 个成员 · 合计并发 {concurrency}', { count: poolMembers.length, concurrency: totalPoolConcurrency }) }}
                  </v-chip>
                  <v-btn
                    v-if="selectedPoolProviderId"
                    icon="mdi-refresh"
                    size="x-small"
                    variant="text"
                    :loading="poolLoading"
                    :aria-label="t('training_workspace.common.actions.refresh', '刷新')"
                    @click="loadPoolMembersForProvider(selectedPoolProviderId)"
                  />
                </div>
              </div>
            </v-card-text>

            <v-table v-if="poolMembers.length" class="governance-desktop-table" density="comfortable">
              <thead>
                <tr>
                  <th>{{ t('training_workspace.governance.table.credential', '凭据') }}</th>
                  <th>{{ t('training_workspace.governance.table.state', '状态') }}</th>
                  <th>{{ t('training_workspace.governance.table.priority', '优先级') }}</th>
                  <th>{{ t('training_workspace.governance.table.concurrency', '并发') }}</th>
                  <th>{{ t('training_workspace.governance.table.rpmLimit', 'RPM 限流') }}</th>
                  <th>{{ t('training_workspace.governance.table.tpmLimit', 'TPM 限流') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="member in poolMembers" :key="member.id">
                  <td>{{ credentialDisplayLabel(member.credential_id) }}</td>
                  <td>
                    <v-chip size="small" variant="tonal" :color="stateColor(member.state)">
                      {{ governanceStateLabel(member.state) }}
                    </v-chip>
                  </td>
                  <td>{{ member.priority }}</td>
                  <td>{{ member.max_concurrency }}</td>
                  <td>{{ member.rpm_limit || t('training_workspace.governance.table.unlimited', '不限') }}</td>
                  <td>{{ member.tpm_limit || t('training_workspace.governance.table.unlimited', '不限') }}</td>
                </tr>
              </tbody>
            </v-table>
            <div v-else class="px-4 pb-4 text-body-2 text-medium-emphasis governance-desktop-table">
              {{ t('training_workspace.governance.platform.poolEmpty', '当前提供方并发池暂无成员，点击「添加公司 API Key」可一步保存并入池。') }}
            </div>

            <template v-if="selectedProviderCredentials.length">
              <v-divider class="my-2" />
              <div class="px-4 pt-3 pb-2 d-flex align-center justify-space-between">
                <h3 class="text-subtitle-2 font-weight-bold mb-0">
                  {{ t('training_workspace.governance.platform.credentialsListTitle', '已保存的公司凭据') }}
                </h3>
                <v-chip size="x-small" variant="tonal">
                  {{ selectedProviderCredentials.length }}
                </v-chip>
              </div>
              <v-table class="governance-desktop-table" density="comfortable">
                <thead>
                  <tr>
                    <th>{{ t('training_workspace.governance.table.credential', '凭据') }}</th>
                    <th>{{ t('training_workspace.governance.table.provider', '提供方') }}</th>
                    <th>{{ t('training_workspace.governance.table.state', '状态') }}</th>
                    <th>{{ t('training_workspace.governance.table.poolState', '池状态') }}</th>
                    <th class="text-right">{{ t('training_workspace.governance.table.actions', '操作') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(cred, idx) in selectedProviderCredentials" :key="cred.id">
                    <td>{{ credentialLabel(idx) }}</td>
                    <td>{{ providerLabel(cred.provider_id) }}</td>
                    <td>
                      <v-chip size="small" variant="tonal" :color="stateColor(cred.state)">
                        {{ governanceStateLabel(cred.state) }}
                      </v-chip>
                    </td>
                    <td>
                      <v-chip
                        size="x-small"
                        variant="tonal"
                        :color="poolCredentialIdSet.has(cred.id) ? 'success' : 'default'"
                      >
                        {{
                          poolCredentialIdSet.has(cred.id)
                            ? t('training_workspace.governance.platform.inPool', '已加入并发池')
                            : t('training_workspace.governance.platform.notInPool', '未加入并发池')
                        }}
                      </v-chip>
                    </td>
                    <td class="text-right">
                      <v-btn
                        v-if="cred.state === 'active' && !poolCredentialIdSet.has(cred.id)"
                        size="small"
                        variant="text"
                        color="primary"
                        :disabled="busy"
                        @click="openPoolBindDialog(cred)"
                      >
                        {{ t('training_workspace.governance.platform.addToPool', '加入公司池') }}
                      </v-btn>
                    </td>
                  </tr>
                </tbody>
              </v-table>
            </template>
          </template>
        </v-card>
      </v-window-item>

      <v-window-item v-if="canUse" value="personal" eager>
        <v-card variant="outlined" class="governance-surface">
          <v-card-title class="governance-card-header">
            <span>{{ t('training_workspace.governance.byok.credentialsTitle', '我的凭据') }}</span>
            <v-chip v-if="userCredentials.length" size="x-small" variant="tonal">
              {{ userCredentials.length }}
            </v-chip>
          </v-card-title>
          <v-divider />

          <v-card-text class="pb-2">
            <v-alert v-if="!activeProviders.length" type="info" variant="tonal" class="mb-3">
              <div class="error-row">
                <span>{{ t('training_workspace.governance.byok.noActiveProviders', '当前没有已启用的模型提供方，需由管理员启用提供方后才能保存个人 API Key。') }}</span>
                <v-btn
                  v-if="canManage"
                  size="small"
                  variant="tonal"
                  color="primary"
                  @click="activeTab = 'providers'"
                >
                  {{ t('training_workspace.governance.byok.goEnableProvider', '前往启用提供方') }}
                </v-btn>
              </div>
            </v-alert>
          </v-card-text>

          <v-table v-if="userCredentials.length" class="governance-desktop-table sm-list-table--page" density="comfortable">
            <thead>
              <tr>
                <th>{{ t('training_workspace.governance.table.provider', '提供方') }}</th>
                <th>{{ t('training_workspace.governance.table.protocol', '协议') }}</th>
                <th>{{ t('training_workspace.governance.table.state', '状态') }}</th>
                <th>{{ t('training_workspace.governance.table.version', '版本') }}</th>
                <th class="text-right">{{ t('training_workspace.governance.table.actions', '操作') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in userCredentials" :key="item.id">
                <td class="font-weight-medium">{{ providerLabel(item.provider_id) }}</td>
                <td>{{ providerProtocol(item.provider_id) ? protocolLabel(providerProtocol(item.provider_id)) : '—' }}</td>
                <td>
                  <v-chip size="small" variant="tonal" :color="stateColor(item.state)">
                    {{ governanceStateLabel(item.state) }}
                  </v-chip>
                </td>
                <td>v{{ item.version }}</td>
                <td class="text-right">
                  <v-btn
                    size="small"
                    variant="text"
                    color="error"
                    :disabled="item.state !== 'active' || busy"
                    @click="requestRevokeByok(item)"
                  >
                    {{ t('training_workspace.governance.byok.revoke', '撤销') }}
                  </v-btn>
                </td>
              </tr>
            </tbody>
          </v-table>
          <div v-else class="governance-empty governance-desktop-table">
            <v-icon icon="mdi-key-variant" size="36" class="text-medium-emphasis mb-2" />
            <div class="text-subtitle-2 font-weight-medium">
              {{ t('training_workspace.governance.byok.empty', '暂无个人凭据') }}
            </div>
            <p class="text-body-2 text-medium-emphasis mt-1 mb-0">
              {{ t('training_workspace.governance.byok.emptyHint', '如需在工作区中使用个人密钥调用模型，可点击「添加个人 API Key」。') }}
            </p>
          </div>
        </v-card>
      </v-window-item>

      <v-window-item v-if="canManageExtensions || canManage" value="extensions" eager>
        <v-alert v-if="!canManageExtensions" type="info" variant="tonal" class="mb-4">
          {{ t('training_workspace.governance.sources.permissionHint', '需要扩展管理权限才能查看或更新扩展策略。') }}
        </v-alert>
        <template v-else>
          <v-card variant="outlined" class="governance-surface mb-4">
            <v-card-title class="governance-card-header">
              <span>{{ t('training_workspace.governance.sources.title', '受信扩展源') }}</span>
              <v-chip size="small" variant="tonal">
                {{ t('training_workspace.governance.sources.count', '共 {count} 个源', { count: extensionSources.length }) }}
              </v-chip>
            </v-card-title>
            <v-divider />
            <v-card-text class="pb-2">
            </v-card-text>
            <v-table v-if="extensionSources.length" class="governance-desktop-table sm-list-table--page" density="comfortable">
              <thead>
                <tr>
                  <th>{{ t('training_workspace.governance.sources.name', '源名称') }}</th>
                  <th>{{ t('training_workspace.governance.table.state', '状态') }}</th>
                  <th>{{ t('training_workspace.governance.table.version', '版本') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in extensionSources" :key="item.name">
                  <td class="font-weight-medium">{{ item.name }}</td>
                  <td>
                    <v-chip size="small" variant="tonal" :color="stateColor(item.state)">
                      {{ governanceStateLabel(item.state) }}
                    </v-chip>
                  </td>
                  <td>v{{ item.version }}</td>
                </tr>
              </tbody>
            </v-table>
            <div v-else class="governance-empty governance-desktop-table">
              <v-icon icon="mdi-puzzle-outline" size="36" class="text-medium-emphasis mb-2" />
              <div class="text-body-2 text-medium-emphasis">
                {{ t('training_workspace.governance.sources.empty', '暂无已登记的受信扩展源，请先在系统配置中完成登记。') }}
              </div>
            </div>
          </v-card>
        </template>
      </v-window-item>

      <v-window-item v-if="canManage" value="usage" eager>
        <v-row class="mb-2">
          <v-col cols="12" sm="4">
            <v-card variant="outlined" class="governance-surface">
              <v-card-text class="governance-stat">
                <span class="text-caption text-medium-emphasis">{{ t('training_workspace.governance.usage.totalSessions', '总推理会话（活跃）') }}</span>
                <strong class="text-h5 mt-1">{{ sessions.length }} ({{ activeSessionsCount }})</strong>
              </v-card-text>
            </v-card>
          </v-col>
          <v-col cols="12" sm="4">
            <v-card variant="outlined" class="governance-surface">
              <v-card-text class="governance-stat">
                <span class="text-caption text-medium-emphasis">{{ t('training_workspace.governance.usage.totalInputTokens', '累计输入 Token') }}</span>
                <strong class="text-h5 mt-1">{{ totalInputTokens.toLocaleString() }}</strong>
              </v-card-text>
            </v-card>
          </v-col>
          <v-col cols="12" sm="4">
            <v-card variant="outlined" class="governance-surface">
              <v-card-text class="governance-stat">
                <span class="text-caption text-medium-emphasis">{{ t('training_workspace.governance.usage.totalOutputTokens', '累计输出 Token') }}</span>
                <strong class="text-h5 mt-1">{{ totalOutputTokens.toLocaleString() }}</strong>
              </v-card-text>
            </v-card>
          </v-col>
        </v-row>

        <v-row>
          <v-col cols="12" lg="6">
            <v-card variant="outlined" class="governance-surface h-100">
              <v-card-title class="governance-card-header">
                <span>{{ t('training_workspace.governance.sessions.title', '全部推理会话') }}</span>
              </v-card-title>
              <v-divider />
              <v-table v-if="sessions.length" class="governance-desktop-table" density="comfortable">
                <thead>
                  <tr>
                    <th>{{ t('training_workspace.governance.table.user', '用户') }}</th>
                    <th>{{ t('training_workspace.governance.table.model', '模型') }}</th>
                    <th>{{ t('training_workspace.governance.table.source', '来源') }}</th>
                    <th>{{ t('training_workspace.governance.table.state', '状态') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in sessions" :key="item.id">
                    <td>{{ t('training_workspace.governance.userReference', '项目成员') }}</td>
                    <td class="font-weight-medium">{{ item.model_id }}</td>
                    <td>{{ credentialSourceLabel(item.credential_source) }}</td>
                    <td>
                      <v-chip size="small" variant="tonal" :color="stateColor(item.state)">
                        {{ governanceStateLabel(item.state) }}
                      </v-chip>
                    </td>
                  </tr>
                </tbody>
              </v-table>
              <div v-else class="governance-empty governance-desktop-table">
                <v-icon icon="mdi-message-text-clock-outline" size="32" class="text-medium-emphasis mb-2" />
                <div class="text-body-2 text-medium-emphasis">
                  {{ t('training_workspace.governance.sessions.empty', '暂无推理会话') }}
                </div>
              </div>
            </v-card>
          </v-col>
          <v-col cols="12" lg="6">
            <v-card variant="outlined" class="governance-surface h-100">
              <v-card-title class="governance-card-header">
                <span>{{ t('training_workspace.governance.usage.title', '全部用量') }}</span>
              </v-card-title>
              <v-divider />
              <v-table v-if="usage.length" class="governance-desktop-table" density="comfortable">
                <thead>
                  <tr>
                    <th>{{ t('training_workspace.governance.table.user', '用户') }}</th>
                    <th>{{ t('training_workspace.governance.table.inputTokens', '输入 Token') }}</th>
                    <th>{{ t('training_workspace.governance.table.outputTokens', '输出 Token') }}</th>
                    <th>{{ t('training_workspace.governance.table.totalTokens', '合计 Token') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in usage" :key="item.id">
                    <td>{{ t('training_workspace.governance.userReference', '项目成员') }}</td>
                    <td>{{ item.input_tokens.toLocaleString() }}</td>
                    <td>{{ item.output_tokens.toLocaleString() }}</td>
                    <td class="font-weight-medium">{{ (item.input_tokens + item.output_tokens).toLocaleString() }}</td>
                  </tr>
                </tbody>
              </v-table>
              <div v-else class="governance-empty governance-desktop-table">
                <v-icon icon="mdi-chart-bar" size="32" class="text-medium-emphasis mb-2" />
                <div class="text-body-2 text-medium-emphasis">
                  {{ t('training_workspace.governance.usage.empty', '暂无用量记录') }}
                </div>
              </div>
            </v-card>
          </v-col>
        </v-row>
      </v-window-item>
    </v-window>

    <WorkspaceAiGovernanceMobileLists
      v-if="!loadError"
      :active-tab="activeTab"
      :can-use="canUse"
      :can-manage="canManage"
      :can-manage-extensions="canManageExtensions"
      :providers="providers"
      :pool-members="poolMembers"
      :user-credentials="userCredentials"
      :sessions="sessions"
      :usage="usage"
      :extension-sources="extensionSources"
      @revoke-byok="requestRevokeByok"
      @toggle-provider="toggleProvider"
      @edit-provider="openEditProvider"
      @select-pool-provider="focusProviderPool"
      @add-platform-key="openPlatformKeyDialog"
    />

    <WorkspaceProviderForm
      v-if="canManage"
      v-model="providerDialogOpen"
      :saving="saving"
      :provider="editingProvider"
      @submit="handleProviderSubmit"
    />

    <v-dialog v-model="byokDialogOpen" max-width="520" :persistent="saving">
      <v-card>
        <v-card-title class="governance-dialog-header">
          <span>{{ t('training_workspace.governance.byok.dialogTitle', '配置个人 API Key') }}</span>
          <v-btn icon="mdi-close" size="small" variant="text" :disabled="saving" @click="byokDialogOpen = false" />
        </v-card-title>
        <v-divider />
        <v-card-text class="pa-5">
          <v-select
            v-model="byok.providerId"
            :items="providerOptions"
            item-title="title"
            item-value="value"
            :return-object="false"
            :error-messages="byokProviderError"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            class="mb-4"
            :label="t('training_workspace.governance.byok.provider', '模型提供方')"
          />
          <v-text-field
            v-model="byok.apiKey"
            type="password"
            autocomplete="new-password"
            :error-messages="byokKeyError"
            :hint="t('training_workspace.governance.byok.apiKeyHint', '至少 8 个字符，首尾不能包含空格。')"
            persistent-hint
            variant="outlined"
            density="comfortable"
            required
            :label="t('training_workspace.governance.byok.apiKey', '个人 API Key')"
          />
        </v-card-text>
        <v-divider />
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" :disabled="saving" @click="byokDialogOpen = false">
            {{ t('training_workspace.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn color="primary" variant="flat" :loading="saving" @click="saveByok">
            {{ t('training_workspace.common.actions.save', '保存') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="platformKeyDialogOpen" max-width="560" :persistent="saving">
      <v-card>
        <v-card-title class="governance-dialog-header">
          <span>{{ t('training_workspace.governance.platform.addKeyDialogTitle', '添加公司 API Key') }}</span>
          <v-btn icon="mdi-close" size="small" variant="text" :disabled="saving" @click="platformKeyDialogOpen = false" />
        </v-card-title>
        <v-divider />
        <v-card-text class="pa-5">
          <v-select
            v-model="platformCredential.providerId"
            :items="providerOptions"
            item-title="title"
            item-value="value"
            :return-object="false"
            :error-messages="platformProviderError"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            class="mb-4"
            :label="t('training_workspace.governance.platform.provider', '提供方')"
          />
          <v-text-field
            v-model="platformCredential.apiKey"
            type="password"
            autocomplete="new-password"
            :error-messages="platformKeyError"
            :hint="t('training_workspace.governance.byok.apiKeyHint', '至少 8 个字符，首尾不能包含空格。')"
            persistent-hint
            variant="outlined"
            density="comfortable"
            required
            class="mb-3"
            :label="t('training_workspace.governance.platform.apiKey', '公司 API Key')"
          />
          <v-checkbox
            v-model="platformCredential.joinAfterSave"
            color="primary"
            density="compact"
            hide-details
            class="mb-3"
            :label="t('training_workspace.governance.platform.joinAfterSave', '保存后立即加入该提供方的并发池')"
          />
          <template v-if="platformCredential.joinAfterSave">
            <v-text-field
              v-model.number="platformCredential.maxConcurrency"
              type="number"
              min="1"
              :error-messages="platformConcurrencyError"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              required
              class="mb-3"
              :label="t('training_workspace.governance.platform.maxConcurrency', '该 Key 最大并发')"
            />
            <v-expansion-panels v-model="platformAdvancedOpen" variant="accordion">
              <v-expansion-panel>
                <v-expansion-panel-title class="text-body-2">
                  {{ t('training_workspace.governance.platform.advancedPoolTitle', '高级优先级与限流（可选）') }}
                </v-expansion-panel-title>
                <v-expansion-panel-text>
                  <v-row dense>
                    <v-col cols="12" sm="4">
                      <v-text-field
                        v-model.number="platformCredential.priority"
                        type="number"
                        min="0"
                        variant="outlined"
                        density="comfortable"
                        hide-details="auto"
                        :label="t('training_workspace.governance.platform.priority', '调度优先级')"
                      />
                    </v-col>
                    <v-col cols="12" sm="4">
                      <v-text-field
                        v-model.number="platformCredential.rpmLimit"
                        type="number"
                        min="0"
                        variant="outlined"
                        density="comfortable"
                        hide-details="auto"
                        :label="t('training_workspace.governance.platform.rpmLimit', '每分钟请求上限（RPM，0 表示不限）')"
                      />
                    </v-col>
                    <v-col cols="12" sm="4">
                      <v-text-field
                        v-model.number="platformCredential.tpmLimit"
                        type="number"
                        min="0"
                        variant="outlined"
                        density="comfortable"
                        hide-details="auto"
                        :label="t('training_workspace.governance.platform.tpmLimit', '每分钟 Token 上限（TPM，0 表示不限）')"
                      />
                    </v-col>
                  </v-row>
                </v-expansion-panel-text>
              </v-expansion-panel>
            </v-expansion-panels>
          </template>
        </v-card-text>
        <v-divider />
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" :disabled="saving" @click="platformKeyDialogOpen = false">
            {{ t('training_workspace.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn color="primary" variant="flat" :loading="saving" @click="savePlatformCredential">
            {{
              platformCredential.joinAfterSave
                ? t('training_workspace.governance.platform.saveAndJoinPool', '保存并加入并发池')
                : t('training_workspace.governance.platform.saveKeyOnly', '仅保存密钥')
            }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="poolBindDialogOpen" max-width="520" :persistent="saving">
      <v-card>
        <v-card-title class="governance-dialog-header">
          <span>{{ t('training_workspace.governance.platform.joinPoolDialogTitle', '将公司凭据加入并发池') }}</span>
          <v-btn icon="mdi-close" size="small" variant="text" :disabled="saving" @click="poolBindDialogOpen = false" />
        </v-card-title>
        <v-divider />
        <v-card-text class="pa-5">
          <v-select
            v-model="pool.providerId"
            :items="providerOptions"
            item-title="title"
            item-value="value"
            :return-object="false"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            class="mb-4"
            :label="t('training_workspace.governance.platform.poolProvider', '池提供方')"
          />
          <v-select
            v-model="pool.credentialId"
            :items="platformCredentialOptions"
            item-title="title"
            item-value="value"
            :return-object="false"
            :error-messages="poolBindCredentialError"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            class="mb-4"
            :label="t('training_workspace.governance.platform.credential', '公司凭据')"
          />
          <v-text-field
            v-model.number="pool.maxConcurrency"
            type="number"
            min="1"
            :error-messages="poolBindConcurrencyError"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            class="mb-3"
            :label="t('training_workspace.governance.platform.maxConcurrency', '该 Key 最大并发')"
          />
          <v-expansion-panels v-model="poolBindAdvancedOpen" variant="accordion">
            <v-expansion-panel>
              <v-expansion-panel-title class="text-body-2">
                {{ t('training_workspace.governance.platform.advancedPoolTitle', '高级优先级与限流（可选）') }}
              </v-expansion-panel-title>
              <v-expansion-panel-text>
                <v-row dense>
                  <v-col cols="12" sm="4">
                    <v-text-field
                      v-model.number="pool.priority"
                      type="number"
                      min="0"
                      variant="outlined"
                      density="comfortable"
                      hide-details="auto"
                      :label="t('training_workspace.governance.platform.priority', '调度优先级')"
                    />
                  </v-col>
                  <v-col cols="12" sm="4">
                    <v-text-field
                      v-model.number="pool.rpmLimit"
                      type="number"
                      min="0"
                      variant="outlined"
                      density="comfortable"
                      hide-details="auto"
                      :label="t('training_workspace.governance.platform.rpmLimit', '每分钟请求上限（RPM，0 表示不限）')"
                    />
                  </v-col>
                  <v-col cols="12" sm="4">
                    <v-text-field
                      v-model.number="pool.tpmLimit"
                      type="number"
                      min="0"
                      variant="outlined"
                      density="comfortable"
                      hide-details="auto"
                      :label="t('training_workspace.governance.platform.tpmLimit', '每分钟 Token 上限（TPM，0 表示不限）')"
                    />
                  </v-col>
                </v-row>
              </v-expansion-panel-text>
            </v-expansion-panel>
          </v-expansion-panels>
        </v-card-text>
        <v-divider />
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" :disabled="saving" @click="poolBindDialogOpen = false">
            {{ t('training_workspace.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn color="primary" variant="flat" :loading="saving" @click="addPoolMember">
            {{ t('training_workspace.governance.platform.addToPool', '加入公司池') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog
      :model-value="Boolean(revokeConfirmTarget)"
      max-width="440"
      :persistent="saving"
      @update:model-value="value => { if (!value && !saving) revokeConfirmTarget = null }"
    >
      <v-card v-if="revokeConfirmTarget">
        <v-card-title class="governance-dialog-header">
          <span>{{ t('training_workspace.governance.byok.revokeConfirmTitle', '撤销个人 API Key') }}</span>
          <v-btn icon="mdi-close" size="small" variant="text" :disabled="saving" @click="revokeConfirmTarget = null" />
        </v-card-title>
        <v-divider />
        <v-card-text class="pa-5">
          {{ t('training_workspace.governance.byok.revokeConfirmBody', '确认撤销「{provider}」的个人 API Key？撤销后无法恢复，正在使用个人凭据的会话将无法继续调用。', { provider: providerLabel(revokeConfirmTarget.provider_id) }) }}
        </v-card-text>
        <v-divider />
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" :disabled="saving" @click="revokeConfirmTarget = null">
            {{ t('training_workspace.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn color="error" variant="flat" :loading="saving" @click="confirmRevokeByok">
            {{ t('training_workspace.governance.byok.revokeConfirmAction', '确认撤销') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<style scoped>
.workspace-ai-governance {
  background: transparent;
  color: rgb(var(--v-theme-on-background));
  margin: 0;
  min-height: 0;
  padding: 0;
}

.workspace-ai-governance__header {
  align-items: center;
  display: flex;
  gap: 16px;
  justify-content: space-between;
  margin-bottom: 16px;
}

.workspace-ai-governance__heading {
  min-width: 0;
}

.workspace-ai-governance__breadcrumb {
  align-items: center;
  color: rgb(var(--v-theme-on-surface-variant));
  display: flex;
  font-size: 13px;
  gap: 5px;
  margin-bottom: 10px;
}

.workspace-ai-governance__breadcrumb span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.workspace-ai-governance__title {
  color: rgb(var(--v-theme-on-background));
  font-size: 18px;
  font-weight: 700;
  line-height: 1.35;
  margin: 0;
}

.workspace-ai-governance__header-actions {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  gap: 8px;
}

.workspace-ai-governance__tabs {
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.governance-surface {
  background: rgb(var(--v-theme-surface));
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.governance-card-header {
  align-items: center;
  display: flex;
  font-size: 16px;
  font-weight: 650;
  gap: 12px;
  justify-content: space-between;
  padding: 14px 20px;
}

.governance-card-header--wrap {
  flex-wrap: wrap;
}

.governance-pool-select {
  min-width: 220px;
}

.governance-stat {
  display: flex;
  flex-direction: column;
  padding: 16px 20px;
}

.governance-empty {
  align-items: center;
  display: flex;
  flex-direction: column;
  justify-content: center;
  padding: 36px 20px;
  text-align: center;
}

.governance-url-cell {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.governance-dialog-header {
  align-items: center;
  display: flex;
  font-size: 1.05rem;
  font-weight: 650;
  justify-content: space-between;
  padding: 16px 20px;
}

.error-row {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
}

.governance-desktop-table :deep(th) {
  white-space: nowrap;
}

.governance-desktop-table :deep(th:first-child),
.governance-desktop-table :deep(td:first-child) {
  padding-left: 20px !important;
}

.governance-desktop-table :deep(th:last-child),
.governance-desktop-table :deep(td:last-child) {
  padding-right: 20px !important;
}

@media (max-width: 600px) {
  .governance-desktop-window { display: none; }
  :deep(.governance-desktop-table) { display: none; }
}
</style>
