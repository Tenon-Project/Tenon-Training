<script setup lang="ts">
import { gibRange } from '../composables/gpuPoolParsers.ts'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { PluginExpandableTitle, PluginSheetHandle } from '@tenon/plugin-ui'
import { useSchedulerI18n } from '../composables/useSchedulerI18n.ts'
import { useGpuInventoryPresentation } from '../composables/useGpuInventoryPresentation.ts'
import type { CatalogDevice, GpuInventoryNode } from '../composables/gpuPoolParsers.ts'

export type NodeDeviceTargetState = 'online' | 'drain' | 'offline'

const props = withDefaults(defineProps<{
  modelValue: boolean
  node: GpuInventoryNode | null
  devices?: CatalogDevice[]
  canManage?: boolean
  savingState?: boolean
}>(), {
  devices: () => [],
  canManage: false,
  savingState: false,
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  'set-device-state': [payload: { nodeUuid: string; acceleratorId?: string; state: NodeDeviceTargetState }]
  'filter-pool': [slugOrName: string]
}>()

const { t } = useSchedulerI18n()
const { statusLabel, statusColor, schedulingReasonLabel, formatMemory, formatHeartbeat } = useGpuInventoryPresentation()

const nodeDevices = computed(() => {
  const current = props.node
  if (!current) return []
  return props.devices.filter(device => device.node_id === current.node_id)
})

function displayHeartbeat(value: string | null): string {
  if (!value || !Number.isFinite(Date.parse(value))) return '—'
  return formatHeartbeat(value)
}

function schedulingGuidance(reason: string): string {
  if (reason === 'node_offline') return t('training_scheduler.gpuPools.inventory.guidance.node_offline', '节点当前离线，请检查节点主机连通性与 Agent 心跳状态。')
  if (reason === 'no_gpu') return t('training_scheduler.gpuPools.inventory.guidance.no_gpu', '节点未上报可用 GPU，将不参与 GPU 训练调度。')
  if (reason === 'no_idle_gpu') return t('training_scheduler.gpuPools.inventory.guidance.no_idle_gpu', '节点 GPU 已全部占用，可等待任务释放或扩容至其他节点。')
  return t('training_scheduler.gpuPools.inventory.guidance.unknown', '暂无法确认节点调度状态，请稍后刷新重试。')
}

function deviceStateLabel(state: string): string {
  if (state === 'online') return t('training_scheduler.gpuPools.deviceStates.online', '在线')
  if (state === 'drain') return t('training_scheduler.gpuPools.deviceStates.drain', '暂停调度')
  if (state === 'offline') return t('training_scheduler.gpuPools.deviceStates.offline', '离线')
  return t('training_scheduler.gpuPools.deviceStates.unknown', '状态未知')
}

function deviceStateColor(state: string): string {
  if (state === 'online') return 'success'
  if (state === 'drain') return 'warning'
  if (state === 'offline') return 'error'
  return 'default'
}

function formatBytesMemory(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return t('training_scheduler.gpuPools.labels.memoryUnknown', '显存未知')
  return formatMemory(bytes / 1024 ** 3)
}

function triggerNodeState(state: NodeDeviceTargetState): void {
  if (!props.node || props.savingState) return
  emit('set-device-state', { nodeUuid: props.node.node_id, state })
}

function triggerSingleDeviceState(acceleratorId: string, state: NodeDeviceTargetState): void {
  if (!props.node || props.savingState) return
  emit('set-device-state', { nodeUuid: props.node.node_id, acceleratorId, state })
}

const mobile = ref(typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 1023px)').matches)
let media: MediaQueryList | null = null
function updateViewport(): void { mobile.value = Boolean(media?.matches) }
onMounted(() => {
  if (typeof window.matchMedia !== 'function') return
  media = window.matchMedia('(max-width: 1023px)')
  updateViewport()
  media.addEventListener('change', updateViewport)
})
onBeforeUnmount(() => media?.removeEventListener('change', updateViewport))
</script>

<template>
  <component
    :is="mobile ? 'v-bottom-sheet' : 'v-navigation-drawer'"
    v-if="node"
    :model-value="modelValue"
    v-bind="mobile ? { closeOnBack: false } : { width: 460, location: 'right', temporary: true }"
    :class="['gpu-node-detail', { 'sm-bottom-sheet': mobile }]"
    :aria-label="t('training_scheduler.gpuPools.inventory.drawer.eyebrow', '节点详情')"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="gpu-node-detail__surface" :class="{ 'sm-bottom-sheet__surface': mobile }">
      <section v-if="modelValue" class="sm-detail-panel sm-detail-panel--scrollable">
        <header class="sm-detail-panel__header">
          <PluginSheetHandle v-if="mobile" :label="t('training_scheduler.sheet.close', '向下拖动或点击关闭')" @close="emit('update:modelValue', false)" />
          <div class="gpu-node-detail__heading">
            <PluginExpandableTitle :title="node.name || t('training_scheduler.gpuPools.labels.unnamedNode', '未命名节点')" :reset-key="node.node_id" collapsible :expand-label="t('training_scheduler.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_scheduler.sheet.collapseTitle', '收起标题')" />
            <div class="text-body-2">{{ node.cpu_model || node.architecture || '—' }} · {{ node.cpu_count || '—' }} vCPU</div>
            <div class="text-caption">{{ t('training_core.poolMemory', '内存') }} {{ gibRange(node.free_memory_bytes, node.memory_bytes) }}</div>
            <div class="text-caption">{{ t('training_core.poolStorage', '存储') }} {{ gibRange(node.free_storage_bytes, node.storage_total_bytes) }}</div>
          </div>
          <v-btn icon="mdi-close" variant="text" size="small" :aria-label="t('training_scheduler.common.close', '关闭')" @click="emit('update:modelValue', false)" />
        </header>
        <div class="sm-detail-panel__body">
          <div class="gpu-node-detail__status">
            <v-chip size="small" :color="statusColor(node.status)" variant="tonal">{{ statusLabel(node.status) }}</v-chip>
            <v-chip size="small" :color="node.schedulable ? 'success' : node.status === 'offline' ? 'default' : 'warning'" variant="tonal">{{ schedulingReasonLabel(node.scheduling_reason) }}</v-chip>
          </div>
          <v-alert v-if="!node.schedulable" :type="node.status === 'offline' ? 'info' : 'warning'" variant="tonal" density="compact" class="mt-4">{{ schedulingGuidance(node.scheduling_reason) }}</v-alert>

          <section class="gpu-node-detail__section">
            <h3>{{ t('training_scheduler.gpuPools.inventory.drawer.overview', '库存概览') }}</h3>
            <dl class="gpu-node-detail__facts">
              <div><dt>{{ t('training_scheduler.gpuPools.inventory.headers.capacity', '空闲 / 总数') }}</dt><dd class="font-weight-semibold">{{ node.idle_gpus }} / {{ node.total_gpus }}</dd></div>
              <div><dt>{{ t('training_scheduler.gpuPools.inventory.headers.heartbeat', '最新心跳') }}</dt><dd>{{ displayHeartbeat(node.last_heartbeat) }}</dd></div>
              <div class="gpu-node-detail__wide">
                <dt>{{ t('training_scheduler.gpuPools.inventory.headers.resourcePool', '资源池') }}</dt>
                <dd>
                  <div v-if="node.resource_pools.length" class="gpu-node-detail__status mt-1">
                    <v-chip v-for="pool in node.resource_pools" :key="pool" size="small" variant="tonal" color="primary" class="cursor-pointer" @click="emit('filter-pool', pool)">{{ pool }}</v-chip>
                  </div>
                  <span v-else class="text-medium-emphasis">{{ t('training_scheduler.gpuPools.inventory.labels.unassignedShort', '未分配') }}</span>
                </dd>
              </div>
            </dl>
          </section>

          <section v-if="canManage && (node.total_gpus > 0 || nodeDevices.length > 0)" class="gpu-node-detail__section">
            <h3>{{ t('training_scheduler.gpuPools.deviceState.nodeActions', '整机快速切换') }}</h3>
            <div class="gpu-node-detail__node-actions">
              <v-btn size="small" rounded="lg" variant="tonal" color="success" prepend-icon="mdi-play-circle-outline" :loading="savingState" @click="triggerNodeState('online')">{{ t('training_scheduler.gpuPools.actions.setOnline', '设为在线') }}</v-btn>
              <v-btn size="small" rounded="lg" variant="tonal" color="warning" prepend-icon="mdi-pause-circle-outline" :loading="savingState" @click="triggerNodeState('drain')">{{ t('training_scheduler.gpuPools.actions.setDrain', '暂停调度') }}</v-btn>
              <v-btn size="small" rounded="lg" variant="tonal" color="error" prepend-icon="mdi-power-plug-off-outline" :loading="savingState" @click="triggerNodeState('offline')">{{ t('training_scheduler.gpuPools.actions.setOffline', '设为离线') }}</v-btn>
            </div>
          </section>

          <section v-if="nodeDevices.length" class="gpu-node-detail__section">
            <h3>{{ t('training_scheduler.gpuPools.inventory.drawer.deviceStates', '单卡设备与维护状态') }}</h3>
            <div v-for="device in nodeDevices" :key="device.accelerator_id" class="gpu-node-detail__device-card">
              <div class="gpu-node-detail__device-top">
                <div class="min-w-0">
                  <div class="font-weight-medium text-body-2">{{ [device.vendor, device.model].filter(Boolean).join(' ') || t('training_scheduler.gpuPools.labels.unknownGpu', '未知 GPU') }}</div>
                  <div class="text-caption text-medium-emphasis gpu-node-detail__mono">{{ device.accelerator_id }} · {{ formatBytesMemory(device.total_memory_bytes) }}</div>
                </div>
                <v-chip size="x-small" :color="deviceStateColor(device.state)" variant="tonal">{{ deviceStateLabel(device.state) }}</v-chip>
              </div>
              <div v-if="canManage" class="gpu-node-detail__device-btns">
                <v-btn size="x-small" rounded="lg" :variant="device.state === 'online' ? 'flat' : 'text'" color="success" :disabled="savingState || device.state === 'online'" @click="triggerSingleDeviceState(device.accelerator_id, 'online')">{{ t('training_scheduler.gpuPools.deviceStates.online', '在线') }}</v-btn>
                <v-btn size="x-small" rounded="lg" :variant="device.state === 'drain' ? 'flat' : 'text'" color="warning" :disabled="savingState || device.state === 'drain'" @click="triggerSingleDeviceState(device.accelerator_id, 'drain')">{{ t('training_scheduler.gpuPools.deviceStates.drain', '暂停调度') }}</v-btn>
                <v-btn size="x-small" rounded="lg" :variant="device.state === 'offline' ? 'flat' : 'text'" color="error" :disabled="savingState || device.state === 'offline'" @click="triggerSingleDeviceState(device.accelerator_id, 'offline')">{{ t('training_scheduler.gpuPools.deviceStates.offline', '离线') }}</v-btn>
              </div>
            </div>
          </section>

          <section v-else class="gpu-node-detail__section">
            <h3>{{ t('training_scheduler.gpuPools.inventory.drawer.deviceGroups', 'GPU 清单') }}</h3>
            <div v-for="device in node.devices" :key="`${device.vendor}-${device.model}-${device.memory_gb}`" class="gpu-node-detail__device">
              <div class="d-flex align-center justify-space-between ga-2">
                <span class="font-weight-medium">{{ [device.vendor, device.model].filter(Boolean).join(' ') || t('training_scheduler.gpuPools.labels.unknownGpu', '未知 GPU') }}</span>
                <span class="text-caption font-weight-medium" :class="device.idle_count > 0 ? 'text-success' : 'text-medium-emphasis'">{{ device.idle_count }} / {{ device.total_count }} {{ t('training_scheduler.gpuPools.inventory.labels.idle', '空闲') }}</span>
              </div>
              <div class="text-body-2 text-medium-emphasis mt-1">{{ formatMemory(device.memory_gb) }}</div>
            </div>
            <div v-if="!node.devices.length" class="text-body-2 text-medium-emphasis">{{ t('training_scheduler.gpuPools.inventory.drawer.noDevices', '暂无 GPU 设备记录') }}</div>
          </section>
        </div>
      </section>
    </div>
  </component>
</template>

<style scoped>
.gpu-node-detail :deep(.v-navigation-drawer__content) { display: flex; flex-direction: column; overflow: hidden; }
.gpu-node-detail__surface { display: flex; flex-direction: column; height: 100%; min-height: 0; overflow: hidden; }
.gpu-node-detail__heading { min-width: 0; flex: 1; }
.gpu-node-detail__status { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.gpu-node-detail__section { margin-top: 22px; }
.gpu-node-detail__section h3 { margin-bottom: 10px; font-size: 0.875rem; font-weight: 650; color: rgb(var(--v-theme-on-surface)); }
.gpu-node-detail__facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin: 0; padding: 12px 14px; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12)); border-radius: var(--sm-radius, 8px); background: rgba(var(--v-theme-surface-variant), 0.25); }
.gpu-node-detail__facts dt { margin-bottom: 3px; color: rgb(var(--v-theme-on-surface-variant)); font-size: 0.75rem; }
.gpu-node-detail__facts dd { min-width: 0; margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.gpu-node-detail__wide { grid-column: 1 / -1; }
.gpu-node-detail__node-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.gpu-node-detail__device { padding-block: 12px; overflow-wrap: anywhere; border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.gpu-node-detail__device-card { padding: 12px; margin-bottom: 8px; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12)); border-radius: var(--sm-radius, 8px); background: rgb(var(--v-theme-surface)); }
.gpu-node-detail__device-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.gpu-node-detail__device-btns { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; padding-top: 8px; border-top: 1px solid rgba(var(--v-border-color), 0.08); }
.gpu-node-detail__mono { font-family: var(--v-font-monospace, ui-monospace, monospace); }
.min-w-0 { min-width: 0; }
.cursor-pointer { cursor: pointer; }
</style>
