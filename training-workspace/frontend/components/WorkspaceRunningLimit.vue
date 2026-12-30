<script setup lang="ts">
import { onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { useWorkspaceApi, workspaceErrorCode } from '../composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from '../composables/workspaceEndpoints.ts'
import { workspaceUuid } from '../composables/workspaceUuid.ts'

interface Slot { id: string; project_id: string|null; project_name: string|null; name: string|null; state: string; version: number; can_stop: boolean }
interface StopDetails { id: string; project_id: string; name: string; state: string; version: number; stop_intent?: { token: string; workspace_version: number }; dirty_state?: string; unsaved_file_count?: number; active_terminal_count?: number; active_task_count?: number; debug_active?: boolean }
const emit = defineEmits<{ retry: [] }>()
const { apiCall, hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const tr = (key:string, fallback:string, params?:Record<string,string|number>) => t('training_workspace.editor.runningLimit.'+key, fallback, params)
const rows = shallowRef<Slot[]>([])
const limit = ref(0)
const loaded = ref(false)
const loading = ref(false)
const busy = ref('')
const pending = ref('')
const selected = shallowRef<StopDetails|null>(null)
const error = ref('')
const acknowledged = ref(false)
const status = ref('')
let destroyed = false
let timer: ReturnType<typeof setTimeout>|undefined
const ctl = new AbortController()
const validVersion = (value:unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0
const states = ['queued','starting','running','idle','stopping','deleting','failed']
function validList(data:unknown): data is {items:Slot[];limit:number} {
  if (!data || typeof data !== 'object' || !('items' in data) || !('limit' in data) || !Array.isArray(data.items) || !validVersion(data.limit)) return false
  return data.items.every((r:Slot)=>r && !!workspaceUuid(r.id) && validVersion(r.version) && states.includes(r.state) &&
      typeof r.can_stop === 'boolean' && (r.project_id === null ? (r.project_name === null && r.name === null && !r.can_stop)
        : !!workspaceUuid(r.project_id) && typeof r.project_name === 'string' && typeof r.name === 'string')) &&
      new Set(data.items.map((r:Slot)=>r.id)).size === data.items.length
}
let failures = 0
function schedule() {
  clearTimeout(timer)
  if (destroyed || document.hidden) return
  const interval = pending.value ? 3000 : 15000
  const delay = failures ? Math.min(60000, 3000 * 2 ** failures) : interval
  timer = setTimeout(() => void refresh(), delay + (pending.value ? 0 : Math.random() * 1000))
}
function visibilityChanged() {
  clearTimeout(timer)
  if (!document.hidden) void refresh()
}
async function refresh() {
  if (destroyed || loading.value) return
  loading.value=true
  try {
    const data = await apiCall<unknown>(c=>c.get(workspaceEndpoints.myRunningWorkspaces(), {signal:ctl.signal}),true)
    if (destroyed) return
    if (!validList(data)) throw new Error('invalid workspace slots')
    failures = 0
    rows.value=data.items
    limit.value=data.limit
    loaded.value=true
    if (pending.value && !rows.value.some(r=>r.id===pending.value)) {
      pending.value=''
      status.value=tr('released','已确认释放运行额度。')
    }
    if (pending.value && rows.value.some(r=>r.id===pending.value && r.can_stop && ['running','idle','failed'].includes(r.state))) {
      // A stop may be rejected (for example Save All failed); never auto-force.
      pending.value=''
      error.value=tr('stopNotReleased','工作区仍占用额度，请检查状态后重新确认结束。')
    }
  } catch {
    failures = Math.min(5, failures + 1)
    if (!destroyed) { rows.value=[]; selected.value=null; loaded.value=false; error.value=tr('loadFailed','无法读取当前运行的工作区，请刷新后重试。') }
  } finally {
    loading.value=false
    schedule()
  }
}
async function choose(row:Slot) {
  if (destroyed || !row.can_stop || !row.project_id || busy.value || pending.value || !hasPermission('plugin.training-workspace.workspace.write')) return
  selected.value=null; acknowledged.value=false; error.value='';status.value=''
  busy.value=row.id
  try {
    const detail=await apiCall<StopDetails>(c=>c.get(workspaceEndpoints.myWorkspaceStop(row.project_id!,row.id),{signal:ctl.signal}),true)
    if (destroyed) return
    if (!detail || detail.id!==row.id || detail.project_id!==row.project_id || !validVersion(detail.version) || detail.version<row.version ||
        !['queued','starting','running','idle','failed'].includes(detail.state) || typeof detail.name!=='string') throw new Error('stop target changed')
    const proof=detail.stop_intent
    if (proof && (proof.workspace_version!==detail.version || typeof proof.token!=='string' || !/^[A-Za-z0-9_-]{32,256}$/.test(proof.token))) throw new Error('invalid stop intent')
    if (['running','idle'].includes(detail.state) && !proof) throw new Error('missing stop intent')
    selected.value=detail
  } catch {
    if (!destroyed) { error.value=tr('refreshStopFailed','工作区状态已变化，或暂时无法确认停止；请刷新后重试。');void refresh() }
  } finally { busy.value='' }
}
async function confirm() {
  const detail=selected.value
  if (destroyed || !detail || !acknowledged.value || busy.value || pending.value || !hasPermission('plugin.training-workspace.workspace.write')) return
  busy.value=detail.id; selected.value=null; error.value=''
  try {
    const op=crypto.randomUUID()
    await apiCall(c=>c.post(workspaceEndpoints.myWorkspaceStop(detail.project_id,detail.id),
      {expected_version:detail.version,operation_id:op,idempotency_key:'workspace-stop:'+detail.id+':'+detail.version+':'+op,
        ...(detail.stop_intent ? {stop_intent:detail.stop_intent.token,allow_unsaved:true}: {})}, {signal:ctl.signal}))
    if (destroyed) return
    pending.value=detail.id
    status.value=tr('stopping','结束请求已提交，正在确认运行资源释放…')
  } catch (e) {
    if (!destroyed) error.value=workspaceErrorCode(e)==='training_workspace.stop_intent_stale'
      ? tr('refreshStopFailed','工作区状态已变化，或暂时无法确认停止；请刷新后重试。')
      : tr('stopFailed','未确认结束成功，请刷新状态后重试。')
  } finally {
    busy.value=''
    if (!destroyed) void refresh()
  }
}
function retry() {
  if (!loaded.value || rows.value.length>=limit.value || pending.value || busy.value || selected.value) return
  emit('retry')
}
function stateLabel(row:Slot) {
  const labels:Record<string,string>={queued:'已排队',starting:'正在启动',running:'运行中',idle:'空闲',stopping:'正在结束',deleting:'正在回收',failed:'未完成释放'}
  return tr('state.'+row.state, labels[row.state] || row.state)
}
onMounted(() => {
  document.addEventListener('visibilitychange', visibilityChanged)
  void refresh()
})
onUnmounted(() => {
  destroyed = true
  document.removeEventListener('visibilitychange', visibilityChanged)
  clearTimeout(timer)
  ctl.abort()
})
</script>
<template>
  <section class="workspace-running-limit" :aria-label="tr('title','当前占用运行额度的工作区')">
    <div class="d-flex align-center justify-space-between ga-2">
      <h3 class="text-subtitle-2">{{ tr('title','当前占用运行额度的工作区') }}</h3>
      <span v-if="loaded" class="text-caption">{{ tr('used','{used} / {limit}',{used:rows.length,limit}) }}</span>
      <v-btn icon="mdi-refresh" size="small" variant="text" :loading="loading" :aria-label="tr('refresh','刷新状态')" @click="refresh" />
    </div>
    <v-progress-linear v-if="loading && !loaded" indeterminate />
    <v-alert v-if="error" type="warning" variant="tonal" density="compact">{{ error }}</v-alert>
    <v-alert v-if="status" type="info" variant="tonal" density="compact" role="status">{{ status }}</v-alert>
    <ul v-if="rows.length" class="workspace-running-limit__rows">
      <li v-for="row in rows" :key="row.id" class="workspace-running-limit__row">
        <div class="workspace-running-limit__identity">
          <strong>{{ row.name || tr('restricted','原项目访问权限已变更') }}</strong>
          <span v-if="row.project_name" class="text-caption text-medium-emphasis">{{ row.project_name }}</span>
          <span class="text-caption">{{ stateLabel(row) }}</span>
        </div>
        <v-btn v-if="row.can_stop" size="small" color="error" variant="outlined" :disabled="!!pending || !!selected || !!busy" :loading="busy===row.id" @click="choose(row)">{{ tr('stop','结束') }}</v-btn>
        <span v-else class="text-caption text-medium-emphasis">{{ tr('waiting','等待释放') }}</span>
      </li>
    </ul>
    <p v-else-if="loaded" class="text-body-2">{{ tr('empty','当前没有占用运行额度的工作区。') }}</p>
    <div v-if="selected" class="workspace-running-limit__confirm">
      <h4>{{ tr('confirmTitle','结束工作区「{name}」？',{name:selected.name}) }}</h4>
      <p>{{ tr('warning','已保存的文件和 Git 数据将保留，但终端进程、调试任务及未保存的内容可能丢失。') }}</p>
      <v-checkbox v-model="acknowledged" density="compact" hide-details :label="tr('acknowledge','我已保存必要修改，并了解结束工作区的风险。')" />
      <div class="d-flex justify-end ga-2">
        <v-btn size="small" variant="text" @click="selected=null">{{ tr('cancel','取消') }}</v-btn>
        <v-btn size="small" color="error" variant="flat" :disabled="!acknowledged" @click="confirm">{{ tr('confirm','确认结束') }}</v-btn>
      </div>
    </div>
    <v-btn v-if="loaded && rows.length<limit && !pending && !selected && !busy" color="primary" variant="flat" block @click="retry">{{ tr('retry','继续打开编辑器') }}</v-btn>
  </section>
</template>
<style scoped>
.workspace-running-limit { display:grid;gap:10px; }
.workspace-running-limit__rows { list-style:none;margin:0;padding:0;max-height:230px;overflow:auto; }
.workspace-running-limit__row { display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px;border-bottom:1px solid rgba(var(--v-border-color),.5); }
.workspace-running-limit__identity { display:grid;min-width:0;overflow-wrap:anywhere; }
.workspace-running-limit__confirm { padding:12px;border:1px solid rgba(var(--v-theme-error),.5);border-radius:8px;display:grid;gap:8px;font-size:14px; }
</style>
