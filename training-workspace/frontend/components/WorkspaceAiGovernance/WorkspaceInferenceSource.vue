<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useWorkspaceApi } from '../../composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from '../../composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from '../../composables/workspaceEndpoints.ts'
import { workspaceUuid } from '../../composables/workspaceUuid.ts'
import type { InferenceProvider, UserCredential } from '../../composables/inferenceGovernanceParsers.ts'

const props = defineProps<{
  projectId: string; repositoryId: string
  providers: InferenceProvider[]; credentials: UserCredential[]
}>()
const emit = defineEmits<{ saved: [] }>()
const { apiCall, hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const label = (key: string, fallback: string) => t(`training_workspace.governance.sourceSelection.${key}`, fallback)
const canUse = computed(() => hasPermission('plugin.training-workspace.workspace.inference.use')
  && hasPermission('plugin.training-workspace.workspace.write'))
const workspaceId = ref('')
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const saved = ref(false)
const providerId = ref('')
const modelId = ref('')
const source = ref<'platform' | 'user' | ''>('')
const providers = computed(() => props.providers.filter(p => p.state === 'active' && p.models_json.length > 0))
const provider = computed(() => providers.value.find(p => p.id === providerId.value))
const modelOptions = computed(() => provider.value?.models_json ?? [])
const hasPersonal = computed(() => props.credentials.some(c => c.provider_id === providerId.value && c.state === 'active'))
const sourceOptions = computed(() => [
  { title: label('platform', '平台统一凭据'), value: 'platform' },
  ...(hasPersonal.value ? [{ title: label('personal', '我的 BYOK'), value: 'user' }] : []),
])
const canSave = computed(() => canUse.value && !!workspaceId.value && !!provider.value
  && modelOptions.value.includes(modelId.value)
  && (source.value === 'platform' || source.value === 'user' && hasPersonal.value)
  && !loading.value && !saving.value)
let controller: AbortController | null = null

watch(providers, items => {
  if (!items.some(p => p.id === providerId.value)) providerId.value = items.length === 1 ? items[0].id : ''
}, { immediate: true })
watch(modelOptions, items => {
  if (!items.includes(modelId.value)) modelId.value = items.length === 1 ? items[0] : ''
}, { immediate: true })
watch([providerId, modelId, source], () => { saved.value = false })
watch(hasPersonal, allowed => { if (!allowed && source.value === 'user') source.value = '' })

function validScope() {
  return canUse.value && workspaceUuid(props.projectId) === props.projectId
    && workspaceUuid(props.repositoryId) === props.repositoryId
}
async function readWorkspace(projectId: string, repositoryId: string, signal: AbortSignal): Promise<string> {
  const result = await apiCall<{ workspace?: { id?: unknown; state?: unknown } | null }>(
    client => client.get(workspaceEndpoints.privateEditor(projectId, repositoryId), { signal }), true)
  const workspace = result?.workspace
  const id = workspaceUuid(workspace?.id)
  if (!id || workspace?.id !== id || !['running', 'idle'].includes(String(workspace.state))) return ''
  return id
}
async function load(): Promise<void> {
  controller?.abort()
  const current = new AbortController()
  controller = current
  workspaceId.value = ''; saved.value = false; error.value = ''; source.value = ''
  saving.value = false; loading.value = false
  if (!validScope()) return
  const { projectId, repositoryId } = props
  loading.value = true
  try {
    const id = await readWorkspace(projectId, repositoryId, current.signal)
    if (!current.signal.aborted) workspaceId.value = id
  } catch {
    if (!current.signal.aborted) error.value = label('loadError', '无法读取当前工作区，请重试。')
  } finally {
    if (!current.signal.aborted) loading.value = false
  }
}
watch(() => [props.projectId, props.repositoryId, canUse.value], load, { immediate: true })
onBeforeUnmount(() => controller?.abort())

async function save(): Promise<void> {
  if (!canSave.value || !validScope() || !controller) return
  const current = controller
  const { projectId, repositoryId } = props
  const id = workspaceId.value
  const chosen = { provider_id: providerId.value, model_id: modelId.value, credential_source: source.value }
  saving.value = true; saved.value = false; error.value = ''
  try {
    const confirmed = await readWorkspace(projectId, repositoryId, current.signal)
    if (current.signal.aborted) return
    if (confirmed !== id || !validScope() || providerId.value !== chosen.provider_id
      || modelId.value !== chosen.model_id || source.value !== chosen.credential_source
      || chosen.credential_source === 'user' && !hasPersonal.value) {
      workspaceId.value = ''
      error.value = label('changed', '工作区或选择已变化，请刷新后重试。')
      return
    }
    const result = await apiCall<Record<string, unknown>>(client => client.post(
      workspaceEndpoints.workspaceInferenceSessions(projectId, id),
      { ...chosen, idempotency_key: `workspace-model-source:${crypto.randomUUID()}` },
      { signal: current.signal }), true)
    if (current.signal.aborted) return
    if (!result || result.workspace_id !== id || result.provider_id !== chosen.provider_id
      || result.model_id !== chosen.model_id || result.credential_source !== chosen.credential_source
      || result.state !== 'active') throw new Error('invalid inference session confirmation')
    saved.value = true
    emit('saved')
  } catch {
    if (!current.signal.aborted) error.value = label('saveError', '未能保存模型来源，请确认凭据可用后重试。')
  } finally {
    if (!current.signal.aborted) saving.value = false
  }
}
</script>

<template>
  <v-card v-if="canUse" variant="outlined" class="mb-4">
    <v-card-title>{{ label('title', '工作区 AI 模型来源') }}</v-card-title>
    <v-card-text>
      <p class="text-body-2 mb-3">{{ label('hint', '仅更改此项目当前私有工作区的模型凭据来源，不会发起模型调用。') }}</p>
      <v-alert v-if="error" type="error" variant="tonal" density="compact" role="alert" class="mb-3">{{ error }}</v-alert>
      <v-alert v-if="saved" type="success" variant="tonal" density="compact" role="status" class="mb-3">{{ label('saved', '模型来源已保存') }}</v-alert>
      <v-progress-linear v-if="loading" indeterminate color="primary" />
      <template v-else-if="workspaceId">
        <v-row dense>
          <v-col cols="12" md="4"><v-select v-model="providerId" :items="providers.map(p => ({title:p.name,value:p.id}))" :label="label('provider', '模型提供方')" :disabled="saving" variant="outlined" density="compact" hide-details /></v-col>
          <v-col cols="12" md="4"><v-select v-model="modelId" :items="modelOptions" :label="label('model', '模型')" :disabled="saving" variant="outlined" density="compact" hide-details /></v-col>
          <v-col cols="12" md="4"><v-select v-model="source" :items="sourceOptions" :label="label('source', '凭据来源')" :disabled="saving" variant="outlined" density="compact" hide-details /></v-col>
        </v-row>
        <p v-if="provider && !hasPersonal" class="text-caption mt-2">{{ label('noPersonal', '请先在个人密钥中添加此提供方的 API Key。') }}</p>
        <div class="d-flex justify-end mt-3"><v-btn color="primary" :loading="saving" :disabled="!canSave" data-testid="workspace-source-save" @click="save">{{ label('save', '保存') }}</v-btn></div>
      </template>
      <template v-else>
        <p class="text-body-2">{{ label('noWorkspace', '请先启动此仓库的专属工作区。') }}</p>
        <v-btn size="small" variant="text" @click="load">{{ label('refresh', '刷新') }}</v-btn>
      </template>
    </v-card-text>
  </v-card>
</template>
