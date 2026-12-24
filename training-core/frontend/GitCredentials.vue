<template>
  <v-container fluid class="git-credentials">
    <header class="git-credentials__header">
      <div />
      <v-btn
        color="default"
        variant="text"
        size="small"
        rounded="lg"
        prepend-icon="mdi-refresh"
        :loading="loading"
        :disabled="loading"
        data-test="git-credentials-refresh"
        @click="reload"
      >{{ t('training_core.gitCredentials.actions.refresh', '刷新') }}</v-btn>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" density="compact" class="mb-4" role="alert">
      <div class="git-credentials__alert">
        <span>{{ loadError }}</span>
        <v-btn size="small" variant="text" @click="reload">
          {{ t('training_core.gitCredentials.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>

    <v-card v-if="repositories.length" variant="tonal" class="mb-4" data-test="git-credentials-clone">
      <v-card-title class="text-subtitle-1">
        {{ t('training_core.gitCredentials.clone.title', '克隆地址') }}
      </v-card-title>
      <v-card-text>
        <p class="text-body-2 text-medium-emphasis mb-3">
          {{ t('training_core.gitCredentials.clone.hint', '用下面的地址克隆；密码处填 Access Token，SSH 地址使用已登记的私钥。') }}
        </p>
        <div
          v-for="repository in repositories"
          :key="repository.id"
          class="git-credentials__clone-row"
        >
          <div class="git-credentials__clone-meta">
            <span class="git-credentials__clone-name">{{ repository.name || repository.id.slice(0, 12) }}</span>
            <span v-if="repository.managed" class="git-credentials__clone-tag">
              {{ t('training_core.gitCredentials.clone.managed', '平台托管') }}
            </span>
          </div>
          <div class="git-credentials__clone-url">
            <code :title="repository.url">{{ repository.url }}</code>
            <v-btn
              size="x-small"
              variant="text"
              :prepend-icon="copiedId === repository.id ? 'mdi-check' : 'mdi-content-copy'"
              @click="copyCloneUrl(repository)"
            >{{ copiedId === repository.id
              ? t('training_core.common.actions.copied', '已复制')
              : t('training_core.common.actions.copy', '复制') }}</v-btn>
            <v-btn
              v-if="repository.managed"
              size="x-small"
              variant="text"
              :loading="probingId === repository.id"
              @click="probeAccess(repository)"
            >{{ t('training_core.gitCredentials.clone.test', '测试连通性') }}</v-btn>
          </div>
          <p v-if="probeResults[repository.id]" class="git-credentials__probe">
            <v-icon size="13" :color="probeResults[repository.id].ok ? 'success' : 'error'">
              {{ probeResults[repository.id].ok ? 'mdi-check-circle-outline' : 'mdi-alert-circle-outline' }}
            </v-icon>
            <span>{{ probeResults[repository.id].detail }}</span>
          </p>
        </div>
      </v-card-text>
    </v-card>

    <v-skeleton-loader v-if="loading && !loaded" type="article" class="git-credentials__skeleton" />

    <template v-else>
      <section v-if="gitIdentity" class="git-credentials__section">
        <div class="git-credentials__section-head">
          <div>
            <h2 class="git-credentials__section-title">{{ t('training_core.gitCredentials.identity.title', 'Git 提交身份') }}</h2>
            <p class="git-credentials__section-hint">{{ gitIdentity.name }} · {{ gitIdentity.email }}</p>
            <p class="git-credentials__section-hint">{{ t('training_core.gitCredentials.identity.hint', '在本地仓库执行配置后，后续提交可关联平台账户。') }}</p>
          </div>
          <v-btn size="small" variant="text" prepend-icon="mdi-content-copy" @click="copyText(gitIdentityCommand)">
            {{ t('training_core.gitCredentials.identity.copyConfig', '复制 Git 配置') }}
          </v-btn>
        </div>
      </section>
      <section class="git-credentials__section">
        <div class="git-credentials__section-head">
          <div>
            <h2 class="git-credentials__section-title">
              {{ t('training_core.gitCredentials.tokens.title', 'Access Token（HTTPS）') }}
            </h2>
            <p class="git-credentials__section-hint">
              {{ t('training_core.gitCredentials.tokens.hint', '克隆或推送时，用户名填写 tenon-git，密码填写此令牌。明文只在创建后显示一次。') }}
            </p>
          </div>
          <v-btn
            color="primary"
            variant="flat"
            size="small"
            rounded="lg"
            prepend-icon="mdi-key-plus"
            data-test="git-token-create-open"
            @click="openTokenDialog"
          >{{ t('training_core.gitCredentials.tokens.create', '新建 Token') }}</v-btn>
        </div>

        <v-alert
          v-if="createdToken"
          type="success"
          variant="tonal"
          density="compact"
          class="mb-3"
          data-test="git-token-created"
        >
          <div class="git-credentials__alert git-credentials__alert--stack">
            <span>{{ t('training_core.gitCredentials.tokens.createdOnce', 'Token 已创建，请立即复制；离开本页后无法再次查看。') }}</span>
            <code class="git-credentials__secret">{{ createdToken }}</code>
            <v-btn size="small" variant="text" prepend-icon="mdi-content-copy" @click="copyText(createdToken)">
              {{ t('training_core.gitCredentials.actions.copy', '复制') }}
            </v-btn>
          </div>
        </v-alert>

        <v-table v-if="tokens.length" class="git-credentials__table" density="comfortable">
          <thead>
            <tr>
              <th scope="col">{{ t('training_core.gitCredentials.tokens.headers.name', '名称') }}</th>
              <th scope="col">{{ t('training_core.gitCredentials.tokens.headers.scope', '权限') }}</th>
              <th scope="col">{{ t('training_core.gitCredentials.tokens.headers.prefix', '前缀') }}</th>
              <th scope="col">{{ t('training_core.gitCredentials.tokens.headers.expires', '过期') }}</th>
              <th scope="col" class="git-credentials__col-actions">{{ t('training_core.gitCredentials.headers.actions', '操作') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in tokens" :key="item.id">
              <td>{{ item.name }}</td>
              <td>
                <v-chip size="x-small" variant="tonal">
                  {{ item.scope === 'write' ? t('training_core.gitCredentials.tokens.scopeWrite', '读写') : t('training_core.gitCredentials.tokens.scopeRead', '只读') }}
                </v-chip>
              </td>
              <td><code>{{ item.token_prefix }}…</code></td>
              <td>{{ formatDate(item.expires_at) }}</td>
              <td class="git-credentials__col-actions">
                <v-btn
                  size="small"
                  variant="text"
                  color="error"
                  :loading="revokingTokenId === item.id"
                  :data-test="`git-token-revoke-${item.id}`"
                  @click="revoke(item)"
                >{{ t('training_core.gitCredentials.tokens.revoke', '吊销') }}</v-btn>
              </td>
            </tr>
          </tbody>
        </v-table>
        <v-alert v-else type="info" variant="tonal" density="compact" data-test="git-tokens-empty">
          {{ t('training_core.gitCredentials.tokens.empty', '还没有 Access Token。创建一个即可在本地克隆与推送。') }}
        </v-alert>
      </section>

      <section class="git-credentials__section">
        <div class="git-credentials__section-head">
          <div>
            <h2 class="git-credentials__section-title">
              {{ t('training_core.gitCredentials.sshKeys.title', 'SSH 公钥') }}
            </h2>
            <p class="git-credentials__section-hint">
              {{ t('training_core.gitCredentials.sshKeys.hint', '登记公钥后可用 SSH 地址克隆，私钥始终只保存在你自己的机器上。') }}
            </p>
          </div>
          <v-btn
            color="primary"
            variant="flat"
            size="small"
            rounded="lg"
            prepend-icon="mdi-key-variant"
            data-test="git-ssh-key-add-open"
            @click="openSshKeyDialog"
          >{{ t('training_core.gitCredentials.sshKeys.add', '添加公钥') }}</v-btn>
        </div>

        <v-table v-if="sshKeys.length" class="git-credentials__table" density="comfortable">
          <thead>
            <tr>
              <th scope="col">{{ t('training_core.gitCredentials.sshKeys.headers.title', '名称') }}</th>
              <th scope="col">{{ t('training_core.gitCredentials.sshKeys.headers.fingerprint', '指纹') }}</th>
              <th scope="col">{{ t('training_core.gitCredentials.sshKeys.headers.created', '添加时间') }}</th>
              <th scope="col" class="git-credentials__col-actions">{{ t('training_core.gitCredentials.headers.actions', '操作') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in sshKeys" :key="item.id">
              <td>{{ item.title }} <span v-if="item.sync_state !== 'active'" class="text-medium-emphasis text-caption">{{ keyState(item) }}</span></td>
              <td><code class="git-credentials__fingerprint">{{ item.fingerprint }}</code></td>
              <td>{{ formatDate(item.created_at) }}</td>
              <td class="git-credentials__col-actions">
                <v-btn v-if="['pending', 'syncing', 'conflict'].includes(item.sync_state)"
                  size="small" variant="text" :loading="syncingKeyId === item.id"
                  :disabled="Boolean(deletingKeyId)" @click="syncKey(item)"
                >{{ t('training_core.gitCredentials.sshKeys.sync', '同步') }}</v-btn>
                <v-btn
                  v-if="!['syncing', 'external'].includes(item.sync_state)"
                  size="small"
                  variant="text"
                  color="error"
                  :loading="deletingKeyId === item.id"
                  :data-test="`git-ssh-key-delete-${item.id}`"
                  @click="removeKey(item)"
                >{{ t('training_core.gitCredentials.sshKeys.remove', '删除') }}</v-btn>
              </td>
            </tr>
          </tbody>
        </v-table>
        <v-alert v-else type="info" variant="tonal" density="compact" data-test="git-ssh-keys-empty">
          {{ t('training_core.gitCredentials.sshKeys.empty', '还没有 SSH 公钥。') }}
        </v-alert>
      </section>
    </template>

    <v-dialog v-model="tokenDialog" max-width="460" persistent>
      <v-card>
        <v-card-title>{{ t('training_core.gitCredentials.tokens.createTitle', '新建 Access Token') }}</v-card-title>
        <v-card-text>
          <v-form ref="tokenForm" @submit.prevent="submitToken">
            <v-text-field
              v-model="tokenName"
              :label="t('training_core.gitCredentials.tokens.nameLabel', '名称')"
              :rules="[requiredRule]"
              variant="outlined"
              density="compact"
              data-test="git-token-name"
            />
            <v-select
              v-model="tokenScope"
              :items="scopeOptions"
              :label="t('training_core.gitCredentials.tokens.scopeLabel', '权限')"
              variant="outlined"
              density="compact"
              data-test="git-token-scope"
            />
            <v-text-field
              v-model.number="tokenTtlDays"
              type="number"
              min="1"
              max="365"
              :label="t('training_core.gitCredentials.tokens.ttlLabel', '有效天数')"
              variant="outlined"
              density="compact"
              data-test="git-token-ttl"
            />
            <v-autocomplete
              v-model="projectId"
              :items="projectOptions"
              :loading="loadingProjects"
              item-title="title"
              item-value="value"
              :label="t('training_core.gitCredentials.tokens.projectLabel', '项目')"
              :rules="[requiredRule]"
              variant="outlined"
              density="compact"
              data-test="git-token-project"
            />
          </v-form>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="tokenDialog = false">
            {{ t('training_core.gitCredentials.actions.cancel', '取消') }}
          </v-btn>
          <v-btn
            color="primary"
            variant="flat"
            :loading="submittingToken"
            data-test="git-token-submit"
            @click="submitToken"
          >{{ t('training_core.gitCredentials.actions.confirm', '确认') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="sshKeyDialog" max-width="520" persistent>
      <v-card>
        <v-card-title>{{ t('training_core.gitCredentials.sshKeys.addTitle', '添加 SSH 公钥') }}</v-card-title>
        <v-card-text>
          <v-form ref="sshKeyForm" @submit.prevent="submitSshKey">
            <v-text-field
              v-model="sshKeyTitle"
              :label="t('training_core.gitCredentials.sshKeys.titleLabel', '名称')"
              :rules="[requiredRule]"
              variant="outlined"
              density="compact"
              data-test="git-ssh-key-title"
            />
            <v-textarea
              v-model="sshKeyText"
              :label="t('training_core.gitCredentials.sshKeys.keyLabel', '公钥内容')"
              :rules="[requiredRule]"
              variant="outlined"
              density="compact"
              rows="4"
              data-test="git-ssh-key-text"
            />
          </v-form>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="sshKeyDialog = false">
            {{ t('training_core.gitCredentials.actions.cancel', '取消') }}
          </v-btn>
          <v-btn
            color="primary"
            variant="flat"
            :loading="submittingKey"
            data-test="git-ssh-key-submit"
            @click="submitSshKey"
          >{{ t('training_core.gitCredentials.actions.confirm', '确认') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'

interface GitAccessToken {
  id: string
  name: string
  scope: string
  token_prefix: string
  expires_at: string | null
  revoked_at: string | null
  last_used_at: string | null
  created_at: string | null
}

interface GitSshKey {
  id: string
  title: string
  fingerprint: string
  public_key: string
  sync_state: string
  last_used_at: string | null
  created_at: string | null
}

interface GitIdentity { name: string; email: string }

interface ListPayload<T> {
  list: T[]
  git_identity?: GitIdentity
}

const route = useRoute()
const { apiCall, showError, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const loaded = ref(false)
const loadError = ref('')
const tokens = ref<GitAccessToken[]>([])
const gitIdentity = ref<GitIdentity | null>(null)
const shellQuote = (value: string): string => "'" + value.replace(/'/g, "'\\''") + "'"
const gitIdentityCommand = computed(() => gitIdentity.value
  ? `git config --local user.name ${shellQuote(gitIdentity.value.name)}\ngit config --local user.email ${shellQuote(gitIdentity.value.email)}`
  : '')
const sshKeys = ref<GitSshKey[]>([])
const repositories = ref<Array<{ id: string; name?: string; url: string; managed?: boolean }>>([])
const copiedId = ref('')
const probingId = ref('')
const probeResults = ref<Record<string, { ok: boolean; detail: string }>>({})
const createdToken = ref('')
const revokingTokenId = ref('')
const deletingKeyId = ref('')
const syncingKeyId = ref('')

const tokenDialog = ref(false)
const tokenName = ref('')
const tokenScope = ref<'read' | 'write'>('read')
const tokenTtlDays = ref(90)
const submittingToken = ref(false)

const sshKeyDialog = ref(false)
const sshKeyTitle = ref('')
const sshKeyText = ref('')
const submittingKey = ref(false)

const projectId = ref(String(route.query.project_id || ''))
const projectOptions = ref<Array<{ title: string; value: string }>>([])
const loadingProjects = ref(false)

const scopeOptions = computed(() => [
  { title: t('training_core.gitCredentials.tokens.scopeRead', '只读'), value: 'read' },
  { title: t('training_core.gitCredentials.tokens.scopeWrite', '读写'), value: 'write' },
])

const requiredRule = (value: unknown): true | string =>
  String(value ?? '').trim() ? true : t('training_core.gitCredentials.errors.required', '此项必填')

function formatDate(value: string | null): string {
  if (!value) return '—'
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return '—'
  return parsed.toLocaleString()
}

async function reload(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const [tokenPayload, keyPayload] = await Promise.all([
      apiCall<ListPayload<GitAccessToken>>(client => client.get(trainingEndpoints.code.gitTokens()), { silent: true }),
      apiCall<ListPayload<GitSshKey>>(client => client.get(trainingEndpoints.code.gitSshKeys()), { silent: true }),
    ])
    tokens.value = Array.isArray(tokenPayload?.list) ? tokenPayload.list : []
    const verifiedIdentity = tokenPayload?.git_identity
    gitIdentity.value = verifiedIdentity && typeof verifiedIdentity.name === 'string' && typeof verifiedIdentity.email === 'string'
      ? verifiedIdentity : null
    sshKeys.value = Array.isArray(keyPayload?.list) ? keyPayload.list : []
    for (const key of sshKeys.value.filter(item => item.sync_state === 'pending')) {
      try {
        const current = await apiCall<GitSshKey>(client => client.post(trainingEndpoints.code.syncGitSshKey(key.id), {}), { silent: true })
        if (current?.id === key.id) sshKeys.value = sshKeys.value.map(item => item.id === key.id ? current : item)
      } catch { /* A pending key remains visible and can be retried. */ }
    }
    await loadRepositories()
    loaded.value = true
  } catch {
    loadError.value = t('training_core.gitCredentials.errors.loadFailed', '凭据加载失败，请重试')
  } finally {
    loading.value = false
  }
}

async function loadRepositories(): Promise<void> {
  // 克隆地址是独立信息：拉取失败不应让整页凭据显示为失败。
  if (!projectId.value.trim()) {
    repositories.value = []
    return
  }
  try {
    const payload = await apiCall<{ list?: Array<{ id: string; url: string; managed?: boolean }> }>(
      client => client.get(trainingEndpoints.code.repositories(projectId.value.trim())),
      { silent: true },
    )
    repositories.value = (Array.isArray(payload?.list) ? payload.list : [])
      .filter(row => Boolean(row?.url))
      .map(row => ({
        id: row.id,
        url: row.url,
        managed: Boolean(row.managed),
        name: (row as { name?: string }).name,
      }))
  } catch {
    repositories.value = []
  }
}

async function copyCloneUrl(repository: { id: string; url: string }): Promise<void> {
  if (!navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(repository.url)
    copiedId.value = repository.id
    window.setTimeout(() => {
      if (copiedId.value === repository.id) copiedId.value = ''
    }, 2000)
  } catch {
    copiedId.value = ''
  }
}

async function probeAccess(repository: { id: string }): Promise<void> {
  if (probingId.value) return
  probingId.value = repository.id
  try {
    const result = await apiCall<{ ok: boolean; detail: string }>(
      client => client.post(
        trainingEndpoints.datasets.gitRepositoryProbe(repository.id),
        { project_id: projectId.value.trim() },
      ),
      { silent: true },
    )
    probeResults.value = {
      ...probeResults.value,
      [repository.id]: {
        ok: Boolean(result?.ok),
        detail: String(result?.detail || ''),
      },
    }
  } catch {
    probeResults.value = {
      ...probeResults.value,
      [repository.id]: { ok: false, detail: t('training_core.gitCredentials.clone.testFailed', '连通性测试失败') },
    }
  } finally {
    probingId.value = ''
  }
}

function openTokenDialog(): void {
  tokenName.value = ''
  tokenScope.value = 'read'
  tokenTtlDays.value = 90
  tokenDialog.value = true
}

async function submitToken(): Promise<void> {
  if (submittingToken.value) return
  if (!tokenName.value.trim() || !projectId.value.trim()) {
    showError(t('training_core.gitCredentials.errors.required', '此项必填'))
    return
  }
  submittingToken.value = true
  try {
    const created = await apiCall<GitAccessToken & { token: string }>(
      client => client.post(trainingEndpoints.code.createGitToken(), {
        project_id: projectId.value.trim(),
        name: tokenName.value.trim(),
        scope: tokenScope.value,
        ttl_days: Number(tokenTtlDays.value) || 90,
      }),
      { silent: true },
    )
    createdToken.value = String(created?.token || '')
    tokenDialog.value = false
    await reload()
  } catch {
    showError(t('training_core.gitCredentials.errors.createFailed', '创建失败，请重试'))
  } finally {
    submittingToken.value = false
  }
}

async function revoke(item: GitAccessToken): Promise<void> {
  if (revokingTokenId.value) return
  revokingTokenId.value = item.id
  try {
    await apiCall(client => client.post(trainingEndpoints.code.revokeGitToken(item.id), {}), { silent: true })
    await reload()
  } catch {
    showError(t('training_core.gitCredentials.errors.revokeFailed', '吊销失败，请重试'))
  } finally {
    revokingTokenId.value = ''
  }
}

function openSshKeyDialog(): void {
  sshKeyTitle.value = ''
  sshKeyText.value = ''
  sshKeyDialog.value = true
}

async function submitSshKey(): Promise<void> {
  if (submittingKey.value) return
  if (!sshKeyTitle.value.trim() || !sshKeyText.value.trim()) {
    showError(t('training_core.gitCredentials.errors.required', '此项必填'))
    return
  }
  submittingKey.value = true
  try {
    await apiCall(client => client.post(trainingEndpoints.code.createGitSshKey(), {
      title: sshKeyTitle.value.trim(),
      public_key: sshKeyText.value.trim(),
    }), { silent: true })
    sshKeyDialog.value = false
    await reload()
  } catch {
    showError(t('training_core.gitCredentials.errors.keyCreateFailed', '公钥添加失败，请检查格式'))
  } finally {
    submittingKey.value = false
  }
}

function keyState(item: GitSshKey): string {
  const states: Record<string, string> = {
    pending: '待同步', syncing: '同步结果待确认', conflict: '公钥冲突',
    external: '已存在于外部账户', revoking: '等待撤销确认',
  }
  return t(`training_core.gitCredentials.sshKeys.states.${item.sync_state}`, states[item.sync_state] || '待同步')
}

async function syncKey(item: GitSshKey): Promise<void> {
  if (syncingKeyId.value) return
  syncingKeyId.value = item.id
  try {
    await apiCall(client => client.post(trainingEndpoints.code.syncGitSshKey(item.id), {}), { silent: true })
    await reload()
  } catch {
    showError(t('training_core.gitCredentials.errors.keyCreateFailed', '公钥同步失败，请重试'))
  } finally {
    syncingKeyId.value = ''
  }
}

async function removeKey(item: GitSshKey): Promise<void> {
  if (deletingKeyId.value) return
  deletingKeyId.value = item.id
  try {
    await apiCall(client => client.post(trainingEndpoints.code.deleteGitSshKey(item.id), {}), { silent: true })
    await reload()
  } catch {
    showError(t('training_core.gitCredentials.errors.keyDeleteFailed', '删除失败，请重试'))
  } finally {
    deletingKeyId.value = ''
  }
}

async function copyText(value: string): Promise<void> {
  if (!value || typeof navigator === 'undefined' || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(value)
    showSuccess(t('training_core.gitCredentials.actions.copied', '已复制'))
  } catch {
    showError(t('training_core.gitCredentials.errors.copyFailed', '复制失败，请手动选择文本'))
  }
}

async function loadProjects(): Promise<void> {
  loadingProjects.value = true
  try {
    const payload = await apiCall<{ list?: Array<{ id: string; name: string }> }>(
      client => client.get(trainingEndpoints.projects.list()),
      { silent: true },
    )
    projectOptions.value = (payload?.list ?? [])
      .filter(item => item && item.id)
      .map(item => ({ title: String(item.name || item.id), value: String(item.id) }))
  } catch {
    projectOptions.value = []
  } finally {
    loadingProjects.value = false
  }
}

onMounted(() => {
  void loadProjects()
  void reload()
})
</script>

<style scoped>
.git-credentials {
  max-width: 1040px;
}

.git-credentials__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 20px;
}

.git-credentials__subtitle {
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-size: 0.86rem;
  max-width: 62ch;
}

.git-credentials__section {
  margin-bottom: 28px;
}

.git-credentials__section-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.git-credentials__section-title {
  font-size: 1rem;
  font-weight: 600;
}

.git-credentials__section-hint {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.8rem;
  max-width: 62ch;
}

.git-credentials__alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.git-credentials__clone-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 0;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
}

.git-credentials__clone-row:first-of-type {
  border-top: 0;
}

.git-credentials__clone-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.git-credentials__clone-name {
  font-size: 0.86rem;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.git-credentials__clone-tag {
  font-size: 0.7rem;
  padding: 0 6px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.git-credentials__clone-url {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.git-credentials__clone-url code {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 0.76rem;
}

.git-credentials__probe {
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 2px 0 0;
  font-size: 0.74rem;
  opacity: 0.85;
  overflow-wrap: anywhere;
}

.git-credentials__alert--stack {
  align-items: flex-start;
  flex-direction: column;
}

.git-credentials__secret {
  display: block;
  width: 100%;
  overflow-wrap: anywhere;
  font-size: 0.78rem;
  padding: 6px 8px;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.git-credentials__fingerprint {
  font-size: 0.72rem;
  overflow-wrap: anywhere;
}

.git-credentials__col-actions {
  text-align: right;
  white-space: nowrap;
}
</style>
