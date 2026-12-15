<template>
  <v-card variant="outlined" class="tensorboard-sessions-panel">
    <v-card-title class="text-subtitle-1 d-flex align-center">
      {{ t('training_core.tensorboardSessions.title', 'TensorBoard 会话') }}
      <v-spacer />
      <v-btn icon="mdi-refresh" size="small" variant="text" :loading="sessionsLoading" :disabled="sessionsLoading || creating"
        :aria-label="t('training_core.common.actions.refresh')" :title="t('training_core.common.actions.refresh')" @click="load" />
      <v-btn
        v-if="canManage"
        size="small"
        variant="tonal"
        color="primary"
        prepend-icon="mdi-plus"
        :disabled="sessionsLoading || creating"
        @click="openCreateDialog = true"
      >
        {{ t('training_core.tensorboardSessions.create', '创建会话') }}
      </v-btn>
    </v-card-title>

    <v-card-text>
      <v-progress-linear v-if="sessionsLoading" indeterminate color="primary" class="mb-3" :aria-label="t('training_core.common.loading')" />
      <v-alert v-if="sessionsError" type="error" variant="tonal" class="mb-3" role="alert">
        <div class="d-flex align-center justify-space-between flex-wrap ga-2">
          <span>{{ sessionsError }}</span>
          <v-btn variant="text" :disabled="sessionsLoading" @click="load">{{ t('training_core.common.actions.retry') }}</v-btn>
        </div>
      </v-alert>
      <div v-if="!sessionsLoading && !sessionsError && sessions.length === 0" class="text-center text-medium-emphasis py-4">
        {{ t('training_core.tensorboardSessions.noSessions', '暂无 TensorBoard 会话') }}
      </div>
      <v-list v-else-if="sessions.length" density="compact">
        <v-list-item v-for="s in sessions" :key="s.id" density="compact">
          <v-list-item-title>
            <v-chip size="x-small" variant="tonal" class="mr-2" :color="statusColor(s.status)">
              {{ statusLabel(s.status) }}
            </v-chip>
            <span class="font-mono text-caption">{{ s.proxy_path }}</span>
          </v-list-item-title>
          <v-list-item-subtitle>
            {{ t('training_core.tensorboardSessions.owner', '所有者') }}: {{ s.owner_name || t('training_core.tensorboardSessions.ownerUnknown', '未知用户') }}
            · {{ t('training_core.tensorboardSessions.expiresAt', '过期时间') }}: {{ formatTime(s.expires_at) }}
          </v-list-item-subtitle>
          <div v-if="s.status === 'failed' && s.error_message" class="text-error text-caption mt-1">
            {{ s.error_message }}
          </div>
          <template #append>
            <v-btn
              size="x-small"
              variant="text"
              color="primary"
              @click="showProxyInfo(s.id)"
            >
              {{ t('training_core.tensorboardSessions.accessInfo', '访问信息') }}
            </v-btn>
            <v-btn
              v-if="canManage && ['failed', 'expired'].includes(s.status)"
              :disabled="Boolean(stopping || extending)"
              :loading="extending === s.id"
              size="x-small"
              variant="text"
              color="primary"
              data-test="tb-retry-session"
              @click="extendSession(s.id, true)"
            >
              {{ t('training_core.tensorboardSessions.retry', '重试') }}
            </v-btn>
            <v-btn
              v-if="canManage && s.status === 'active'"
              :disabled="Boolean(stopping || extending)"
              :loading="extending === s.id"
              size="x-small"
              variant="text"
              color="primary"
              data-test="tb-extend-session"
              @click="extendSession(s.id, false)"
            >
              {{ t('training_core.tensorboardSessions.extend', '延长') }}
            </v-btn>
            <v-btn
              v-if="canManage && ['active', 'preparing'].includes(s.status)"
              :disabled="Boolean(stopping || extending)"
              :loading="stopping === s.id"
              size="x-small"
              variant="text"
              color="error"
              @click="stopSession(s.id)"
            >
              {{ t('training_core.tensorboardSessions.stop', '停止') }}
            </v-btn>
          </template>
        </v-list-item>
      </v-list>
    </v-card-text>

    <v-dialog :model-value="proxyInfoDialog" @update:model-value="!$event && closeProxyInfo()" max-width="1200">
      <v-card>
        <v-card-title>
          {{ t('training_core.tensorboardSessions.accessInfo', '访问信息') }}
        </v-card-title>
        <v-card-text v-if="proxyInfo">
          <v-alert
            :type="proxyInfo.openable ? 'success' : proxyInfo.status === 'failed' ? 'error' : 'info'"
            variant="tonal"
            class="mb-3"
          >
            <div>
              {{
                proxyInfo.openable
                  ? t('training_core.tensorboardSessions.openable', '会话代理已就绪')
                  : proxyReasonText(proxyInfo.reason)
              }}
            </div>
            <div v-if="proxyInfo.error_message" class="text-caption mt-1">
              {{ proxyInfo.error_message }}
            </div>
          </v-alert>
          <v-list density="compact">
            <v-list-item>
              <v-list-item-title>{{ t('training_core.tensorboardSessions.proxyPath', '代理路径') }}</v-list-item-title>
              <v-list-item-subtitle class="font-mono">{{ proxyInfo.proxy_path || '-' }}</v-list-item-subtitle>
            </v-list-item>
            <v-list-item>
              <v-list-item-title>{{ t('training_core.tensorboardSessions.eventFiles', '事件文件') }}</v-list-item-title>
              <v-list-item-subtitle>{{ proxyInfo.parsed_event_file_count }} / {{ proxyInfo.event_file_count }}</v-list-item-subtitle>
            </v-list-item>
            <v-list-item>
              <v-list-item-title>{{ t('training_core.tensorboardSessions.metricsIngested', '已摄取指标') }}</v-list-item-title>
              <v-list-item-subtitle>{{ proxyInfo.metrics_ingested }}</v-list-item-subtitle>
            </v-list-item>
            <v-list-item>
              <v-list-item-title>{{ t('training_core.tensorboardSessions.accessMode', '访问模式') }}</v-list-item-title>
              <v-list-item-subtitle>
                {{
                  proxyInfo.openable
                    ? t('training_core.tensorboardSessions.embeddedAccess', '嵌入 TensorBoard 代理')
                    : t('training_core.tensorboardSessions.ingestedMetrics', '使用 Tracking 指标视图')
                }}
              </v-list-item-subtitle>
            </v-list-item>
          </v-list>
          <div v-if="proxyInfo.openable" class="tensorboard-sessions-panel__frame-wrap mt-4">
            <v-progress-linear v-if="!proxyFrameUrl" indeterminate color="primary" />
            <iframe
              v-else
              :src="proxyFrameUrl"
              class="tensorboard-sessions-panel__frame"
              sandbox="allow-scripts allow-same-origin"
              referrerpolicy="no-referrer"
              :title="t('training_core.tensorboardSessions.embeddedTitle', 'TensorBoard 训练指标')"
            />
          </div>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn
            v-if="canManage && proxyInfo && ['failed', 'expired'].includes(proxyInfo.status)"
            variant="tonal"
            color="primary"
            :disabled="Boolean(stopping || extending)"
            :loading="extending === proxyInfo.id"
            data-test="tb-dialog-retry-session"
            @click="extendSession(proxyInfo.id, true)"
          >
            {{ t('training_core.tensorboardSessions.retry', '重试') }}
          </v-btn>
          <v-btn variant="text" @click="closeProxyInfo">
            {{ t('training_core.common.actions.close', '关闭') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="openCreateDialog" max-width="600">
      <v-card>
        <v-card-title>
          {{ t('training_core.tensorboardSessions.create', '创建会话') }}
        </v-card-title>
        <v-card-text>
          <v-text-field
            v-model="createForm.logdir_object_prefix"
            :label="t('training_core.tensorboardSessions.logdirPrefix', '日志目录前缀')"
            :placeholder="`tb-events/${jobId || 'job-id'}/`"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            class="mb-3"
            :error-messages="formErrors.logdir_object_prefix"
          />
          <v-text-field
            v-model.number="createForm.expires_seconds"
            :label="t('training_core.tensorboardSessions.extendSeconds', '延长秒数')"
            type="number"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            hint="60-86400"
            persistent-hint
            :error-messages="formErrors.expires_seconds"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="openCreateDialog = false">
            {{ t('training_core.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn color="primary" :loading="creating" @click="createSession">
            {{ t('training_core.common.actions.confirm', '确认') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-card>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { trainingApiErrorMessage, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingPolling } from './composables/useTrainingPolling.ts'

interface Session {
  id: string
  project_id: string
  run_id: string | null
  job_id: string | null
  proxy_path: string
  status: string
  error_message?: string | null
  owner_user_id: number
  owner_name?: string
  logdir_object_prefix: string
  expires_at: string | null
  last_accessed_at: string | null
}

interface SessionProxyInfo extends Session {
  proxy_url: string
  openable: boolean
  reason: string
  metrics_available: boolean
  access_mode: string
  event_file_count: number
  parsed_event_file_count: number
  failed_event_file_count: number
  metrics_ingested: number
}

interface SessionProxyTicket {
  proxy_url: string
  cookie_name: string
  expires_at: string
  max_age_seconds: number
}

const props = defineProps<{
  projectId: string
  runId?: string
  jobId?: string
  canManage?: boolean
}>()

const { t } = useTrainingI18n()
const { apiCall, confirm, showSuccess, showError } = useTrainingApi()

const sessions = ref<Session[]>([])
const sessionsLoading = ref(true)
const sessionsError = ref('')
let sessionsController: AbortController | undefined
const openCreateDialog = ref(false)
const proxyInfoDialog = ref(false)
const proxyInfo = ref<SessionProxyInfo | null>(null)
const proxyFrameUrl = ref('')
const creating = ref(false)
const stopping = ref('')
const extending = ref('')
let generation = 0
let proxySerial = 0
let intent: { body: string; key: string } | undefined
const createForm = ref({
  logdir_object_prefix: '',
  expires_seconds: 3600,
})
const formErrors = ref<Record<string, string>>({})

async function load(options: { silent?: boolean } = {}): Promise<void> {
  if (sessionsController) return
  const silent = Boolean(options.silent)
  if (!silent) {
    sessionsLoading.value = true
    sessionsError.value = ''
  }
  const controller = new AbortController()
  sessionsController = controller
  const params: Record<string, string | number | boolean | null | undefined> = {}
  if (props.runId) params.run_id = props.runId
  if (props.jobId) params.job_id = props.jobId
  try {
    const data = await apiCall(client => client.get<Session[]>(
      trainingEndpoints.tensorboardSessions.list(props.projectId, params),
      { signal: controller.signal },
    ), { silent: true })
    if (controller.signal.aborted) return
    if (!Array.isArray(data)) throw new Error('Invalid TensorBoard session list')
    sessions.value = data
    sessionsError.value = ''
    sessionPolling.schedule(data.some(item => item.status === 'preparing'))
  } catch {
    sessionPolling.cancel()
    if (!controller.signal.aborted && !silent) sessionsError.value = t('training_core.tensorboardSessions.loadFailed')
  } finally {
    if (sessionsController === controller) {
      if (!silent) sessionsLoading.value = false
      sessionsController = undefined
    }
  }
}

const sessionPolling = useTrainingPolling(
  () => load({ silent: true }),
  {
    baseDelayMs: 3_000,
    maxDelayMs: 15_000,
    onInactive: () => {
      sessionsController?.abort()
      sessionsController = undefined
    },
  },
)

async function createSession() {
  if (creating.value || !props.canManage) return
  const scope = generation
  formErrors.value = {}
  creating.value = true
  try {
    const body: Record<string, unknown> = {
      logdir_object_prefix: createForm.value.logdir_object_prefix,
      expires_seconds: createForm.value.expires_seconds,
    }
    if (props.runId) body.run_id = props.runId
    if (props.jobId) body.job_id = props.jobId

    const fingerprint = JSON.stringify(body)
    if (intent?.body !== fingerprint) intent = { body: fingerprint, key: crypto.randomUUID() }
    const headers = { 'Idempotency-Key': intent.key }
    const result = await apiCall(client => client.post<Session>(
      trainingEndpoints.tensorboardSessions.create(props.projectId), body, { headers },
    ), { silent: true })
    if (scope !== generation) return
    if (!result?.id) throw new Error()
    intent = undefined
    if (result.status === 'failed') {
      showError(t('training_core.tensorboardSessions.createFailed', '创建 TensorBoard 会话失败，请重试'))
      await refresh()
      return
    }
    showSuccess(t('training_core.tensorboardSessions.createSuccess', '会话已创建'))
    openCreateDialog.value = false
    createForm.value.logdir_object_prefix = props.jobId ? `tb-events/${props.jobId}/` : ''
    createForm.value.expires_seconds = 3600
    await refresh()
  } catch (err: unknown) {
    if (scope !== generation) return
    if (err && typeof err === 'object' && 'response' in err) {
      const resp = (err as { response?: { data?: { message?: string; fields?: Record<string, string> } } }).response
      if (resp?.data?.fields) {
        formErrors.value = resp.data.fields
      } else {
        showError(trainingApiErrorMessage(err, t('training_core.tensorboardSessions.createFailed', '创建 TensorBoard 会话失败，请重试')))
      }
    } else {
      showError(trainingApiErrorMessage(err, t('training_core.tensorboardSessions.createFailed', '创建 TensorBoard 会话失败，请重试')))
    }
  } finally {
    if (scope === generation) creating.value = false
  }
}

function refresh() {
  sessionPolling.reset()
  sessionsController?.abort()
  sessionsController = undefined
  return load()
}

async function extendSession(sessionId: string, isRetry: boolean) {
  if (extending.value || stopping.value || !props.canManage) return
  const scope = generation
  extending.value = sessionId
  try {
    const result = await apiCall(client => client.post<Session>(
      trainingEndpoints.tensorboardSessions.extend(sessionId),
      { expires_seconds: 3600 },
    ), { silent: true })
    if (scope !== generation) return
    if (!result?.id) throw new Error()
    showSuccess(
      isRetry
        ? t('training_core.tensorboardSessions.retrySuccess', '已重新发起 TensorBoard 会话准备')
        : t('training_core.tensorboardSessions.extendSuccess', '会话有效期已延长'),
    )
    const reopenDialog = proxyInfoDialog.value && proxyInfo.value?.id === sessionId
    await refresh()
    if (reopenDialog && scope === generation) {
      await showProxyInfo(sessionId)
    }
  } catch (err) {
    if (scope === generation) {
      showError(trainingApiErrorMessage(err, t('training_core.common.errors.unknown', '未知错误')))
    }
  } finally {
    if (scope === generation) extending.value = ''
  }
}

async function stopSession(sessionId: string) {
  if (stopping.value || !props.canManage) return
  const scope = generation
  stopping.value = sessionId
  try {
    if (!await confirm(t('training_core.common.actions.confirm'),
      t('training_core.tensorboardSessions.confirmStop', '确认停止此会话？'))) return
    if (scope !== generation || !props.canManage || !sessions.value.some(s => s.id === sessionId)) return
    const result = await apiCall(client => client.post<Session>(trainingEndpoints.tensorboardSessions.stop(sessionId), {}), { silent: true })
    if (scope !== generation) return
    if (result?.id !== sessionId || result.status !== 'stopped') throw new Error()
    closeProxyInfo()
    showSuccess(t('training_core.tensorboardSessions.stopSuccess', '会话已停止'))
    await refresh()
  } catch (err) {
    if (scope === generation) showError(trainingApiErrorMessage(err, t('training_core.common.errors.unknown', '未知错误')))
  } finally {
    if (scope === generation) stopping.value = ''
  }
}

async function showProxyInfo(sessionId: string) {
  closeProxyInfo()
  const serial = proxySerial
  const data = await apiCall(async (client) => {
    return await client.get(trainingEndpoints.tensorboardSessions.proxyInfo(sessionId))
  }).catch(() => {
    // error handled by apiCall
    return null
  })
  if (serial !== proxySerial || !data || typeof data !== 'object' || !('id' in data) || data.id !== sessionId) return
  proxyInfo.value = data as SessionProxyInfo
  proxyInfoDialog.value = true
  if (!proxyInfo.value.openable) return
  const ticket = await apiCall(async (client) => {
    return await client.post<SessionProxyTicket>(
      trainingEndpoints.tensorboardSessions.proxyTicket(sessionId),
      {},
    )
  }).catch(() => null)
  if (serial === proxySerial) proxyFrameUrl.value = ticket?.proxy_url || ''
}

function closeProxyInfo(): void {
  ++proxySerial
  proxyInfoDialog.value = false
  proxyFrameUrl.value = ''
  proxyInfo.value = null
}

function proxyReasonText(reason: string): string {
  const key = reason || 'proxy_not_configured'
  const labels: Record<string, string> = {
    proxy_not_configured: '未检测到可用 TensorBoard 反向代理，请使用已摄取的 Tracking 指标查看数据',
    preparing: '正在下载事件文件并启动 TensorBoard',
    failed: 'TensorBoard 会话启动失败，请查看会话错误并重试',
    service_not_running: 'TensorBoard 本地服务未运行',
    ready: 'TensorBoard 代理已就绪',
    stopped: 'TensorBoard 会话已停止',
    expired: 'TensorBoard 会话已过期',
    archived: 'TensorBoard 会话已归档',
  }
  return labels[key]
    ? t(`training_core.tensorboardSessions.proxyReasons.${key}`, labels[key])
    : t('training_core.tensorboardSessions.proxyNotReady', '未检测到可用 TensorBoard 反向代理，请使用已摄取的 Tracking 指标查看数据')
}

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    preparing: '准备中',
    active: '活跃',
    failed: '失败',
    stopped: '已停止',
    expired: '已过期',
    archived: '已归档',
  }
  return labels[status]
    ? t(`training_core.tensorboardSessions.${status}`, labels[status])
    : t('training_core.tensorboardSessions.status', '状态')
}

function statusColor(status: string): string {
  const map: Record<string, string> = {
    preparing: 'info',
    active: 'success',
    failed: 'error',
    stopped: 'warning',
    expired: 'error',
    archived: 'grey',
  }
  return map[status] || 'grey'
}

function formatTime(value: string | null): string {
  if (!value) return '-'
  try {
    return new Date(value).toLocaleString()
  } catch {
    return value
  }
}

watch(() => [props.projectId, props.runId, props.jobId], () => {
  ++generation
  sessionPolling.cancel()
  closeProxyInfo()
  sessions.value = []
  intent = undefined
  stopping.value = ''
  creating.value = openCreateDialog.value = false
  formErrors.value = {}
  createForm.value = { logdir_object_prefix: props.jobId ? `tb-events/${props.jobId}/` : '', expires_seconds: 3600 }
  void refresh()
}, { immediate: true })
onBeforeUnmount(() => {
  ++generation
  ++proxySerial
  sessionPolling.cancel()
  sessionsController?.abort()
})
</script>

<style scoped>
.tensorboard-sessions-panel__frame-wrap {
  min-height: 480px;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
}

.tensorboard-sessions-panel__frame {
  display: block;
  width: 100%;
  min-height: 70vh;
  border: 0;
  background: rgb(var(--v-theme-surface));
}
</style>
