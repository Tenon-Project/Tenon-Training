<script setup lang="ts">
import { useWorkspaceI18n } from '../../composables/useWorkspaceI18n.ts'
import type {
  ExtensionSource,
  InferenceProvider,
  InferenceSession,
  InferenceUsage,
  PoolMember,
  UserCredential,
} from '../../composables/inferenceGovernanceParsers.ts'

export type GovernanceSectionTab = 'providers' | 'personal' | 'extensions' | 'usage'

const props = withDefaults(defineProps<{
  activeTab?: GovernanceSectionTab
  canUse: boolean
  canManage: boolean
  canManageExtensions: boolean
  providers: InferenceProvider[]
  poolMembers?: PoolMember[]
  userCredentials: UserCredential[]
  sessions: InferenceSession[]
  usage: InferenceUsage[]
  extensionSources: ExtensionSource[]
}>(), {
  activeTab: 'providers',
  poolMembers: () => [],
})

const emit = defineEmits<{
  revokeByok: [item: UserCredential]
  toggleProvider: [item: InferenceProvider]
  editProvider: [item: InferenceProvider]
  selectPoolProvider: [item: InferenceProvider]
  addPlatformKey: []
}>()

const { t } = useWorkspaceI18n()

function providerLabel(providerId: string): string {
  return props.providers.find(item => item.id === providerId)?.name
    || t('training_workspace.governance.unknownProvider', '已登记提供方')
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
</script>

<template>
  <div class="governance-mobile-lists">
    <section v-if="props.canUse && (!props.canManage || props.activeTab === 'personal')" class="mobile-section">
      <h2 class="text-subtitle-1 mobile-section-title">{{ t('training_workspace.governance.byok.credentialsTitle', '我的凭据') }}</h2>
      <v-card v-for="item in props.userCredentials" :key="item.id" class="governance-mobile-card" variant="outlined">
        <v-card-text>
          <div class="mobile-card-heading">
            <strong>{{ providerLabel(item.provider_id) }}</strong>
            <v-chip size="x-small" variant="tonal" :color="stateColor(item.state)">
              {{ governanceStateLabel(item.state) }}
            </v-chip>
          </div>
          <dl class="mobile-card-fields">
            <div><dt>{{ t('training_workspace.governance.table.state', '状态') }}</dt><dd>{{ governanceStateLabel(item.state) }}</dd></div>
            <div><dt>{{ t('training_workspace.governance.table.version', '版本') }}</dt><dd>v{{ item.version }}</dd></div>
          </dl>
          <v-btn
            v-if="item.state === 'active'"
            size="small"
            variant="text"
            color="error"
            :aria-label="t('training_workspace.governance.byok.revokeFor', '撤销 {provider} 的凭据', { provider: providerLabel(item.provider_id) })"
            @click="emit('revokeByok', item)"
          >
            {{ t('training_workspace.governance.byok.revoke', '撤销') }}
          </v-btn>
        </v-card-text>
      </v-card>
      <v-alert v-if="!props.userCredentials.length" type="info" variant="tonal" class="mobile-empty">
        {{ t('training_workspace.governance.byok.empty', '暂无个人凭据') }}
      </v-alert>
    </section>

    <section v-if="props.canManage && props.activeTab === 'providers'" class="mobile-section">
      <h2 class="text-subtitle-1 mobile-section-title">{{ t('training_workspace.governance.provider.title', '默认模型提供方') }}</h2>
      <v-card v-for="item in props.providers" :key="item.id" class="governance-mobile-card" variant="outlined">
        <v-card-text>
          <div class="mobile-card-heading">
            <strong>{{ item.name }}</strong>
            <v-chip size="x-small" variant="tonal" :color="stateColor(item.state)">
              {{ governanceStateLabel(item.state) }}
            </v-chip>
          </div>
          <dl class="mobile-card-fields">
            <div><dt>{{ t('training_workspace.governance.table.protocol', '协议') }}</dt><dd>{{ protocolLabel(item.protocol) }}</dd></div>
            <div><dt>{{ t('training_workspace.governance.table.concurrency', '并发') }}</dt><dd>{{ item.max_concurrency }}</dd></div>
            <div class="mobile-card-field--wide"><dt>{{ t('training_workspace.governance.provider.modelsTitle', '默认模型列表') }}</dt><dd>{{ item.models_json.join(', ') }}</dd></div>
          </dl>
          <div class="d-flex flex-wrap ga-1 mt-1">
            <v-btn size="small" variant="text" @click="emit('editProvider', item)">
              {{ t('training_workspace.governance.provider.edit', '编辑') }}
            </v-btn>
            <v-btn size="small" variant="text" color="primary" @click="emit('selectPoolProvider', item)">
              {{ t('training_workspace.governance.provider.managePool', '并发池') }}
            </v-btn>
            <v-btn
              size="small"
              variant="text"
              :color="item.state === 'active' ? 'warning' : 'success'"
              :aria-label="t('training_workspace.governance.provider.toggleFor', '切换 {provider} 状态', { provider: item.name })"
              @click="emit('toggleProvider', item)"
            >
              {{ item.state === 'active' ? t('training_workspace.governance.provider.disable', '停用') : t('training_workspace.governance.provider.enable', '启用') }}
            </v-btn>
          </div>
        </v-card-text>
      </v-card>
      <v-alert v-if="!props.providers.length" type="info" variant="tonal" class="mobile-empty">
        {{ t('training_workspace.governance.provider.empty', '暂无已登记提供方') }}
      </v-alert>

      <div v-if="props.providers.length" class="d-flex align-center justify-space-between ga-2 mt-4 mb-2">
        <h3 class="text-subtitle-2 mobile-section-title mb-0">{{ t('training_workspace.governance.platform.poolMembersTitle', '并发池成员') }}</h3>
        <v-btn
          size="x-small"
          color="primary"
          variant="tonal"
          prepend-icon="mdi-key-plus"
          :disabled="!props.providers.some(item => item.state === 'active')"
          @click="emit('addPlatformKey')"
        >
          {{ t('training_workspace.governance.platform.addKeyAction', '添加公司 API Key') }}
        </v-btn>
      </div>
      <template v-if="props.providers.length">
        <v-card v-for="(member, idx) in props.poolMembers" :key="member.id" class="governance-mobile-card" variant="outlined">
          <v-card-text>
            <div class="mobile-card-heading">
              <strong>{{ t('training_workspace.governance.credentialReference', '平台凭据 {index}', { index: idx + 1 }) }}</strong>
              <v-chip size="x-small" variant="tonal" :color="stateColor(member.state)">
                {{ governanceStateLabel(member.state) }}
              </v-chip>
            </div>
            <dl class="mobile-card-fields">
              <div><dt>{{ t('training_workspace.governance.table.concurrency', '并发') }}</dt><dd>{{ member.max_concurrency }}</dd></div>
              <div><dt>{{ t('training_workspace.governance.table.priority', '优先级') }}</dt><dd>{{ member.priority }}</dd></div>
            </dl>
          </v-card-text>
        </v-card>
        <v-alert v-if="!props.poolMembers.length" type="info" variant="tonal" class="mobile-empty">
          {{ t('training_workspace.governance.platform.poolEmpty', '当前提供方并发池暂无成员，点击「添加公司 API Key」可一步保存并入池。') }}
        </v-alert>
      </template>
    </section>

    <section v-if="props.canManageExtensions && props.activeTab === 'extensions'" class="mobile-section">
      <h2 class="text-subtitle-1 mobile-section-title">{{ t('training_workspace.governance.sources.title', '受信扩展源') }}</h2>
      <v-card v-for="item in props.extensionSources" :key="item.name" class="governance-mobile-card" variant="outlined">
        <v-card-text>
          <div class="mobile-card-heading">
            <strong>{{ item.name }}</strong>
            <v-chip size="x-small" variant="tonal" :color="stateColor(item.state)">
              {{ governanceStateLabel(item.state) }}
            </v-chip>
          </div>
          <dl class="mobile-card-fields">
            <div><dt>{{ t('training_workspace.governance.table.version', '版本') }}</dt><dd>v{{ item.version }}</dd></div>
          </dl>
        </v-card-text>
      </v-card>
      <v-alert v-if="!props.extensionSources.length" type="info" variant="tonal" class="mobile-empty">
        {{ t('training_workspace.governance.sources.empty', '暂无已登记的受信扩展源，请先在系统配置中完成登记。') }}
      </v-alert>
    </section>

    <template v-if="props.canManage && props.activeTab === 'usage'">
      <section class="mobile-section">
        <h2 class="text-subtitle-1 mobile-section-title">{{ t('training_workspace.governance.sessions.title', '全部推理会话') }}</h2>
        <v-card v-for="item in props.sessions" :key="item.id" class="governance-mobile-card" variant="outlined">
          <v-card-text>
            <div class="mobile-card-heading">
              <strong>{{ item.model_id }}</strong>
              <v-chip size="x-small" variant="tonal" :color="stateColor(item.state)">
                {{ governanceStateLabel(item.state) }}
              </v-chip>
            </div>
            <dl class="mobile-card-fields">
              <div><dt>{{ t('training_workspace.governance.table.source', '来源') }}</dt><dd>{{ credentialSourceLabel(item.credential_source) }}</dd></div>
              <div><dt>{{ t('training_workspace.governance.table.user', '用户') }}</dt><dd>{{ t('training_workspace.governance.userReference', '项目成员') }}</dd></div>
            </dl>
          </v-card-text>
        </v-card>
        <v-alert v-if="!props.sessions.length" type="info" variant="tonal" class="mobile-empty">
          {{ t('training_workspace.governance.sessions.empty', '暂无推理会话') }}
        </v-alert>
      </section>

      <section class="mobile-section">
        <h2 class="text-subtitle-1 mobile-section-title">{{ t('training_workspace.governance.usage.title', '全部用量') }}</h2>
        <v-card v-for="item in props.usage" :key="item.id" class="governance-mobile-card" variant="outlined">
          <v-card-text>
            <div class="mobile-card-heading"><strong>{{ t('training_workspace.governance.userReference', '项目成员') }}</strong></div>
            <dl class="mobile-card-fields">
              <div><dt>{{ t('training_workspace.governance.table.inputTokens', '输入 Token') }}</dt><dd>{{ item.input_tokens }}</dd></div>
              <div><dt>{{ t('training_workspace.governance.table.outputTokens', '输出 Token') }}</dt><dd>{{ item.output_tokens }}</dd></div>
            </dl>
          </v-card-text>
        </v-card>
        <v-alert v-if="!props.usage.length" type="info" variant="tonal" class="mobile-empty">
          {{ t('training_workspace.governance.usage.empty', '暂无用量记录') }}
        </v-alert>
      </section>
    </template>
  </div>
</template>

<style scoped>
.governance-mobile-lists { display: none; }
.mobile-section { margin: 0 0 20px; }
.mobile-section-title { margin: 0 0 10px; }
.governance-mobile-card { background: rgb(var(--v-theme-surface)); border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity)); margin-bottom: 10px; }
.mobile-card-heading { align-items: flex-start; display: flex; gap: 10px; justify-content: space-between; }
.mobile-card-fields { display: grid; gap: 8px; grid-template-columns: repeat(2, minmax(0, 1fr)); margin: 12px 0 8px; }
.mobile-card-fields div { min-width: 0; }
.mobile-card-field--wide { grid-column: 1 / -1; }
.mobile-card-fields dt { color: rgba(var(--v-theme-on-surface), .62); font-size: .75rem; }
.mobile-card-fields dd { margin: 2px 0 0; overflow-wrap: anywhere; }
.mobile-empty { margin-bottom: 10px; }

@media (max-width: 600px) {
  .governance-mobile-lists { display: block; }
}
</style>
