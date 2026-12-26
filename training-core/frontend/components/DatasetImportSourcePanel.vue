<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref, shallowRef, watch, type Component } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { formatDateTime } from '../composables/useFormatting.ts'
import { readComponentMeta, type DatasetImportSource, type DatasetImportEditSeed, type PluginComponentLoaderHost } from '../utils/importComponents.ts'

const props = defineProps<{
  projectId: string; datasetId: string; versionId: string; branchId?: string; branchName?: string; branchLocked?: boolean;
  datasetName?: string; versionNames?: string[]; canWrite?: boolean; history?: boolean; allowBranchBootstrap?: boolean;
}>()
const emit = defineEmits<{ update: [seed: DatasetImportEditSeed] }>()
const { apiCall, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()
const host = inject<PluginComponentLoaderHost | null>('pluginFrontendHost', null)
const coreSource = ref<DatasetImportSource | null>(null)
const pluginSources = shallowRef<Record<string, DatasetImportSource | null>>({})
const providers = shallowRef<{ provider: string; component: Component }[]>([])
const scope = computed(() => [props.projectId, props.datasetId, props.versionId].join(':'))
const source = computed(() => coreSource.value || Object.values(pluginSources.value).find(Boolean) || null)
const loading = ref(false)
const bootstrapMain = computed(() => Boolean(source.value?.requires_branch && !props.branchId && props.allowBranchBootstrap))
const branchMissing = computed(() => Boolean(source.value?.requires_branch && !props.branchId && !bootstrapMain.value))
let serial = 0
async function load() {
  const token = ++serial
  coreSource.value = null
  pluginSources.value = {}
  if (!props.projectId || !props.datasetId || !props.versionId) return
  loading.value = true
  try {
    const value = await apiCall<DatasetImportSource | null>(client => client.get(trainingEndpoints.datasets.datasetImportSource(props.projectId, props.datasetId, props.versionId)), { silent: true })
    if (token === serial && value?.provider) coreSource.value = value
  } catch { /* Source metadata is unavailable; leave dataset details usable. */ }
  finally { if (token === serial) loading.value = false }
}
async function discover() {
  if (!host?.listComponents || !host.loadComponent) return
  try {
    const entries = await host.listComponents('widget')
    if (!Array.isArray(entries)) return
    const result: typeof providers.value = []
    for (const entry of entries) {
      const meta = readComponentMeta(entry)
      const provider = meta?.props?.dataset_detail_import_source
      if (!meta || typeof provider !== 'string' || result.some(item => item.provider === provider)) continue
      if (typeof meta.required_permission === 'string' && meta.required_permission && !hasPermission(meta.required_permission)) continue
      const component = await host.loadComponent(meta.plugin_id!, meta.entry_file!, meta).catch(() => null)
      if (component) result.push({ provider, component })
    }
    providers.value = result
  } catch { /* Optional source contributions are isolated. */ }
}
function setSource(provider: string, value: DatasetImportSource | null, responseScope: string) {
  if (responseScope !== scope.value || (value && value.provider !== provider)) return
  pluginSources.value = { ...pluginSources.value, [provider]: value }
}
function externalUrl(value?: string) {
  if (!value) return ''
  try {
    const url = new URL(value)
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) return ''
    return url.href
  } catch { return '' }
}
function internalUrl(value?: string) {
  return value && /^\/plugins\/[a-z0-9-]+\//i.test(value) && !value.includes('\\') && !/[\x00-\x20]/.test(value) ? value : ''
}
function nextVersion() {
  const existing = new Set(props.versionNames || [])
  const match = /^v(\d+)$/.exec(source.value?.version || '')
  if (match) {
    let number = Number(match[1]) + 1
    while (existing.has('v' + number)) number++
    return 'v' + number
  }
  const base = 'import-' + new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)
  let label = base, suffix = 2
  while (existing.has(label)) label = `${base}-${suffix++}`
  return label
}
function update() {
  const value = source.value
  if (!value?.parameters || !value.can_update || !props.canWrite || props.branchLocked || branchMissing.value || props.history) return
  const parameters: Record<string, string | number> = { ...value.parameters, dataset_name: props.datasetName || String(value.parameters.dataset_name || '') }
  if ('version' in parameters) parameters.version = nextVersion()
  else parameters.version_label = nextVersion()
  emit('update', { provider: value.provider, runId: value.run_id || '', parameters,
    target: { datasetId: props.datasetId, versionId: props.versionId, branchId: props.branchId || '', branchName: bootstrapMain.value ? 'main' : props.branchName, ...(bootstrapMain.value ? { bootstrapMain: true } : {}) } })
}
const immutableRevision = computed(() => /^[a-f0-9]{40,64}$/i.test(source.value?.resolved_revision || ''))
const sourceLabel = computed(() => source.value?.provider_label || (source.value?.provider === 'hf' ? 'Hugging Face' : source.value?.provider === 'modelscope' ? 'ModelScope' : source.value?.provider || ''))
watch(scope, load, { immediate: true })
onMounted(discover)
onBeforeUnmount(() => { ++serial })
</script>

<template>
  <component v-for="provider in providers" :key="scope + ':' + provider.provider" :is="provider.component"
    :project-id="projectId" :dataset-id="datasetId" :version-id="versionId"
    @source="(value: DatasetImportSource | null, responseScope: string) => setSource(provider.provider, value, responseScope)" />
  <section v-if="source" class="dataset-origin">
    <div class="dataset-origin__title">
      <v-icon size="17" color="primary">mdi-cloud-download-outline</v-icon>
      <strong>{{ t('training_core.datasetDetail.importSource.title', '导入来源') }}</strong>
    </div>
    <dl class="dataset-origin__data">
      <div><dt>{{ t('training_core.datasetDetail.importSource.provider', '来源') }}</dt><dd>{{ sourceLabel }}</dd></div>
      <div v-if="source.connection?.name"><dt>{{ t('training_core.datasetDetail.importSource.connection', '源连接') }}</dt><dd>{{ source.connection.name }}</dd></div>
      <div v-if="source.repo_id"><dt>{{ t('training_core.datasetDetail.importSource.repository', '远端仓库') }}</dt><dd>{{ source.repo_id }}</dd></div>
      <div v-if="source.source_id"><dt>{{ source.resource_label || source.source_kind || t('training_core.datasetDetail.importSource.provider', '来源') }}</dt><dd>{{ source.source_name || '' }} #{{ source.source_id }}</dd></div>
      <div v-if="source.revision && !(immutableRevision && source.revision === source.resolved_revision)"><dt>{{ t('training_core.datasetDetail.importSource.revision', '分支 / 标签') }}</dt><dd>{{ source.revision }}</dd></div>
      <div v-if="source.resolved_revision && (immutableRevision || source.resolved_revision !== source.revision)"><dt>{{ immutableRevision ? t('training_core.datasetDetail.importSource.commit', '导入提交') : t('training_core.datasetDetail.importSource.resolvedRevision', '解析修订') }}</dt><dd><code :title="source.resolved_revision">{{ immutableRevision ? source.resolved_revision.slice(0, 12) : source.resolved_revision }}</code></dd></div>
      <div v-if="source.template_id"><dt>{{ t('training_core.datasetDetail.importSource.template', '训练模板') }}</dt><dd>{{ source.template_name || source.template_id }}</dd></div>
      <div v-if="source.version"><dt>{{ t('training_core.datasetDetail.importSource.version', '导入版本') }}</dt><dd>{{ source.version }}</dd></div>
      <div v-if="source.run_id && !source.run_url"><dt>{{ t('training_core.datasetDetail.importSource.record', '导入记录') }}</dt><dd><code :title="source.run_id">{{ source.run_id.slice(0, 12) }}</code></dd></div>
      <div v-if="source.imported_at"><dt>{{ t('training_core.datasetDetail.importSource.time', '导入时间') }}</dt><dd>{{ formatDateTime(source.imported_at) }}</dd></div>
    </dl>
    <div class="dataset-origin__actions">
      <v-btn v-if="externalUrl(source.source_url)" :href="externalUrl(source.source_url)" target="_blank" rel="noopener noreferrer" prepend-icon="mdi-open-in-new" size="small" variant="text">{{ t('training_core.datasetDetail.importSource.open', '访问来源') }}</v-btn>
      <v-btn v-if="internalUrl(source.connection_settings_url)" :to="internalUrl(source.connection_settings_url)" size="small" variant="text">{{ t('training_core.datasetDetail.importSource.settings', '连接设置') }}</v-btn>
      <v-btn v-if="internalUrl(source.run_url)" :to="internalUrl(source.run_url)" size="small" variant="text">{{ t('training_core.datasetDetail.importSource.record', '导入记录') }}</v-btn>
      <v-btn v-if="!history && canWrite && source.can_update && source.parameters && !branchLocked && !branchMissing" color="primary" size="small" variant="tonal" prepend-icon="mdi-refresh" @click="update">{{ t('training_core.datasetDetail.importSource.update', '更新数据集') }}</v-btn>
    </div>
    <p v-if="!history && canWrite && (!source.can_update || branchLocked || branchMissing)" class="dataset-origin__unavailable">{{ branchLocked ? t('training_core.datasetDetail.importSource.locked', '当前分支已锁定') : branchMissing ? t('training_core.datasetDetail.importSource.branchMissing', '请选择目标分支') : t('training_core.datasetDetail.importSource.unavailable', '当前来源无法更新') }}</p>
  </section>
  <p v-else-if="history" class="text-body-2 text-medium-emphasis">{{ loading ? t('training_core.common.loading', '加载中…') : t('training_core.datasetDetail.importSource.empty', '没有可核实的导入来源') }}</p>
</template>

<style scoped>
.dataset-origin { padding: 16px; border: 1px solid rgba(var(--v-theme-on-surface),.12); border-radius:var(--sm-radius,8px); background:rgb(var(--v-theme-surface)); }
.dataset-origin__title { display:flex; align-items:center; gap:8px; font-size:14px; margin-bottom:14px; }
.dataset-origin__data { display:grid; gap:10px; margin:0; font-size:12px; }
.dataset-origin__data div { display:grid; grid-template-columns:minmax(80px,auto) minmax(0,1fr); gap:8px; }
.dataset-origin__data dt { color:rgba(var(--v-theme-on-surface),.65); }
.dataset-origin__data dd { margin:0; overflow-wrap:anywhere; }
.dataset-origin__data code { font-size:11px; }
.dataset-origin__actions { display:flex; flex-wrap:wrap; gap:4px; margin-top:12px; }
.dataset-origin__unavailable { font-size:12px; color:rgba(var(--v-theme-on-surface),.65); margin:8px 0 0; }
</style>
