<template>
  <div class="job-resource-selector">
    <!-- 1. 计算类型选择（AWS / 阿里云 / Cloudflare 风格规格卡） -->
    <div
      class="job-resource-selector__tiers"
      role="radiogroup"
      :aria-label="t('training_core.jobSubmit.resources.kindLabel', '资源类型')"
      data-test="resource-kind-toggle"
    >
      <button
        type="button"
        role="radio"
        class="job-resource-selector__tier"
        :class="{ 'job-resource-selector__tier--active': !isCpuMode }"
        :aria-checked="!isCpuMode"
        :disabled="loading"
        data-test="resource-kind-gpu"
        @click="updateKind('gpu')"
      >
        <div class="job-resource-selector__tier-top">
          <div class="job-resource-selector__tier-title">
            <span class="job-resource-selector__tier-icon" aria-hidden="true">
              <v-icon icon="mdi-expansion-card-variant" size="18" />
            </span>
            <strong>{{ t('training_core.jobSubmit.resources.gpuOption', 'GPU') }}</strong>
          </div>
          <span
            class="job-resource-selector__tier-badge"
            :class="capacity.free_gpus_total > 0 ? 'job-resource-selector__tier-badge--ok' : 'job-resource-selector__tier-badge--empty'"
          >
            {{ t('training_core.jobSubmit.resources.capacitySummary', '可用 GPU') }} {{ capacity.free_gpus_total }} / {{ capacity.total_gpus }}
          </span>
        </div>
        <p class="job-resource-selector__tier-desc">
          {{ t('training_core.jobSubmit.resources.gpuDesc', '按厂商、卡数与显存约束自动调度空闲 GPU 设备') }}
        </p>
      </button>

      <button
        type="button"
        role="radio"
        class="job-resource-selector__tier"
        :class="{ 'job-resource-selector__tier--active': isCpuMode }"
        :aria-checked="isCpuMode"
        :disabled="loading"
        data-test="resource-kind-cpu"
        @click="updateKind('cpu')"
      >
        <div class="job-resource-selector__tier-top">
          <div class="job-resource-selector__tier-title">
            <span class="job-resource-selector__tier-icon" aria-hidden="true">
              <v-icon icon="mdi-cpu-64-bit" size="18" />
            </span>
            <strong>{{ t('training_core.jobSubmit.resources.cpuOption', 'CPU') }}</strong>
          </div>
          <span
            class="job-resource-selector__tier-badge"
            :class="cpuNodes > 0 ? 'job-resource-selector__tier-badge--ok' : 'job-resource-selector__tier-badge--empty'"
          >
            {{ t('training_core.jobSubmit.resources.cpuCapacitySummary', '可用 CPU 节点') }} {{ cpuNodes }}
          </span>
        </div>
        <p class="job-resource-selector__tier-desc" data-test="cpu-selection-summary">
          {{ t('training_core.jobSubmit.resources.cpuSummary', 'CPU 任务 · 单节点执行槽（不占用 GPU 设备）') }}
        </p>
      </button>
    </div>

    <!-- 2. 库存告警提示 -->
    <v-alert v-if="!loading && isCpuMode && cpuNodes === 0" type="warning" density="compact" variant="tonal" class="job-resource-selector__alert">
      {{ t('training_core.jobSubmit.resources.cpuNodesUnavailable', '没有可调度 CPU 任务的在线节点，请稍后重试或联系管理员。') }}
    </v-alert>
    <v-alert v-else-if="!loading && !isCpuMode && capacity.total_gpus === 0" type="warning" density="compact" variant="tonal" class="job-resource-selector__alert">
      <div class="job-resource-selector__alert-row">
        <span>{{ t('training_core.jobSubmit.resources.noCapacity', '当前没有可调度的 GPU，请稍后重试或联系管理员。') }}</span>
        <v-btn
          v-if="cpuNodes > 0"
          size="x-small"
          variant="tonal"
          color="warning"
          rounded="lg"
          @click="updateKind('cpu')"
        >{{ t('training_core.jobSubmit.resources.switchToCpu', '改用 CPU 运行') }}</v-btn>
      </div>
    </v-alert>
    <v-alert
      v-else-if="!loading && !isCpuMode && modelValue.vendor && selectedTotalGpuCount === 0"
      type="warning"
      density="compact"
      variant="tonal"
      class="job-resource-selector__alert"
    >
      {{ t('training_core.jobSubmit.resources.selectionUnavailable', '当前库存不足以满足所选 GPU 约束') }}
    </v-alert>
    <v-alert v-else-if="!loading && !isCpuMode && selectionAvailable && willQueue" type="info" density="compact" variant="tonal" class="job-resource-selector__alert" role="status">
      {{ t('training_core.jobSubmit.resources.willQueue', '当前匹配资源正在使用，提交后将排队等待资源释放。') }}
    </v-alert>
    <v-alert v-if="lowGpuMemorySelection" type="info" density="compact" variant="tonal" class="job-resource-selector__alert">
      {{ t('training_core.jobSubmit.resources.lowGpuMemoryHint', '所选 GPU 单卡显存不超过 8 GiB。运行大型模型时可降低 batch 或图像尺寸，减少显存不足。') }}
    </v-alert>

    <div v-if="!isCpuMode" class="job-resource-selector__grid">
      <div class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.resources.vendor', 'GPU 厂商') }} <span aria-hidden="true">*</span></label>
        <v-select
          :model-value="modelValue.vendor"
          :items="vendorOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details="auto"
          :placeholder="t('training_core.jobSubmit.resources.vendorPlaceholder', '选择 GPU 厂商')"
          required
          :disabled="loading || vendorOptions.length === 0"
          @update:model-value="value => updateVendor(String(value || ''))"
        />
      </div>

      <div class="job-resource-selector__field">
        <label>{{ gpuModelLabel }}</label>
        <v-select
          :aria-label="gpuModelLabel"
          :model-value="modelValue.gpuModel || ''"
          :items="gpuModelOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details="auto"
          :disabled="loading || gpuModelOptions.length < 2"
          @update:model-value="value => updateGpuModel(String(value || ''))"
        />
      </div>

      <div v-if="!modelValue.manualNodes" class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.fields.gpuCount', 'GPU 数量') }} <span aria-hidden="true">*</span></label>
        <v-select
          data-test="gpu-count-select"
          :model-value="modelValue.gpuCount"
          :items="gpuCountOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details="auto"
          required
          :disabled="!selectionAvailable || gpuCountOptions.length === 0"
          @update:model-value="value => updateGpuCount(Number(value || 1))"
        />
      </div>

      <div class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.resources.minMemory', '最低显存 GiB（可选）') }}</label>
        <v-text-field
          :model-value="modelValue.minMemoryGb || ''"
          type="number"
          min="0"
          step="1"
          density="compact"
          variant="outlined"
          hide-details="auto"
          :placeholder="t('training_core.jobSubmit.resources.minMemoryPlaceholder', '不限')"
          suffix="GiB"
          :disabled="loading || capacity.total_gpus === 0"
          @update:model-value="value => updateMinMemory(value)"
        />
      </div>
    </div>

    <div class="job-resource-selector__grid job-resource-selector__grid--compute">
      <div class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.resources.cpuArchitecture', 'CPU 架构') }}</label>
        <v-select
          :aria-label="t('training_core.jobSubmit.resources.cpuArchitecture', 'CPU 架构')"
          :model-value="modelValue.cpuArchitecture || ''"
          :items="cpuArchitectureOptions"
          :disabled="loading || cpuArchitectureOptions.length < 2"
          density="compact" variant="outlined" hide-details="auto"
          @update:model-value="cpuArchitecture => emitSelection({ ...modelValue, cpuArchitecture: String(cpuArchitecture || '') })"
        />
      </div>
      <div class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.resources.cpuModel', 'CPU 型号') }}</label>
        <v-select
          :aria-label="t('training_core.jobSubmit.resources.cpuModel', 'CPU 型号')"
          :model-value="modelValue.cpuModel || ''"
          :items="cpuModelOptions"
          :disabled="loading || cpuModelOptions.length < 2"
          density="compact"
          variant="outlined"
          hide-details="auto"
          @update:model-value="cpuModel => emitSelection({ ...modelValue, cpuModel: String(cpuModel || '') })"
        />
      </div>
      <div class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.resources.cpuCount', 'vCPU') }}</label>
        <v-text-field
          :aria-label="t('training_core.jobSubmit.resources.cpuCount', 'vCPU')"
          :model-value="modelValue.cpuCores ?? ''"
          :placeholder="t('training_core.jobSubmit.resources.minMemoryPlaceholder', '不限')"
          type="number"
          min="1"
          step="1"
          density="compact"
          variant="outlined"
          hide-details="auto"
          @update:model-value="value => updateCompute('cpuCores', value)"
        />
      </div>
      <div class="job-resource-selector__field">
        <label>{{ t('training_core.jobSubmit.resources.ram', '内存') }}</label>
        <v-text-field
          :aria-label="t('training_core.jobSubmit.resources.ram', '内存')"
          :model-value="modelValue.memoryGib ?? ''"
          :placeholder="t('training_core.jobSubmit.resources.minMemoryPlaceholder', '不限')"
          suffix="GiB"
          type="number"
          min="1"
          step="1"
          density="compact"
          variant="outlined"
          hide-details="auto"
          @update:model-value="value => updateCompute('memoryGib', value)"
        />
      </div>
    </div>
    <v-alert v-if="resourceError" type="warning" density="compact" variant="tonal" class="job-resource-selector__alert">
      {{ resourceError }}
    </v-alert>

    <section v-if="nodeOptions.length || modelValue.manualNodes">
      <v-switch
        :model-value="Boolean(modelValue.manualNodes)"
        :label="t('training_core.jobSubmit.resources.manualNodes', '指定节点')"
        density="compact"
        hide-details
        @update:model-value="manualNodes => emitSelection({ ...modelValue, manualNodes: Boolean(manualNodes), nodes: [] })"
      />
      <div
        v-if="modelValue.manualNodes"
        class="job-resource-selector__nodes"
        tabindex="0"
        role="region"
        :aria-label="nodeListLabel"
      >
        <table>
          <thead>
            <tr>
              <th scope="col">{{ nodeListLabel }}</th>
              <th scope="col">{{ t('training_core.jobSubmit.resources.cpuArchitecture', 'CPU 架构') }}</th>
              <th scope="col">{{ t('training_core.jobSubmit.resources.cpuModel', 'CPU 型号') }}</th>
              <th scope="col">{{ t('training_core.jobSubmit.resources.cpuCount', 'vCPU') }}</th>
              <th scope="col">{{ t('training_core.jobSubmit.resources.ram', '内存') }}</th>
              <th v-if="!isCpuMode" scope="col">{{ gpuModelLabel }}</th>
              <th v-if="!isCpuMode" scope="col">{{ t('training_core.jobSubmit.resources.nodeGpuCount', 'GPU 卡数') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="{ node, free, total, computeAvailable, gpuModels } in nodeOptions" :key="node.node_uuid">
              <th scope="row">
                <label class="job-resource-selector__node-name">
                  <input
                    :type="isCpuMode ? 'radio' : 'checkbox'"
                    :name="isCpuMode ? cpuNodeGroup : undefined"
                    :checked="selectedNodes.has(node.node_uuid)"
                    :disabled="loading || ((!computeAvailable || (!isCpuMode && !total)) && !selectedNodes.has(node.node_uuid))"
                    @change="toggleNode(node.node_uuid, $event)"
                  />
                  {{ node.node_name || node.node_uuid }}
                </label>
              </th>
              <td>{{ nodeCpuArchitecture(node) || '—' }}</td>
              <td>{{ nodeCpuModel(node) || t('training_core.jobSubmit.resources.cpuModelUnknown', '未采集') }}</td>
              <td>{{ node.cpu_count ? `${node.free_cpu_count ?? 0} / ${node.cpu_count}` : '—' }}</td>
              <td>{{ node.memory_bytes
                ? `${(Number(node.free_memory_bytes ?? 0) / 1024 ** 3).toFixed(1)} / ${(node.memory_bytes / 1024 ** 3).toFixed(1)} GiB`
                : '—' }}</td>
              <td v-if="!isCpuMode">{{ gpuModels || '—' }}</td>
              <td v-if="!isCpuMode">
                <select
                  v-if="selectedNodes.has(node.node_uuid)"
                  :aria-label="t('training_core.jobSubmit.resources.nodeGpuCountLabel', '{node} 的 GPU 卡数', { node: node.node_name || node.node_uuid })"
                  :value="selectedNodes.get(node.node_uuid)?.gpuCount"
                  :disabled="loading || !total"
                  @change="updateNodeCount(node.node_uuid, $event)"
                >
                  <option v-for="count in Math.min(total, 500)" :key="count" :value="count">{{ count }}</option>
                </select>
                <span v-else>{{ free }} / {{ total }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 4. 统一容量摘要栏（仅存在实际库存细项或已选约束时展示，避免空库存下与顶部规格卡重复） -->
    <section
      v-if="(!isCpuMode && (vendorInventory.length > 0 || capacity.total_gpus > 0)) || (isCpuMode && cpuNodes > 0)"
      class="job-resource-selector__summary-bar"
      aria-live="polite"
      :aria-label="t('training_core.jobSubmit.resources.inventoryAria', 'GPU 库存')"
    >
      <div class="job-resource-selector__summary-main">
        <span class="job-resource-selector__summary-label">{{ t('training_core.jobSubmit.resources.capacitySummaryTitle', '容量摘要') }}</span>
        <template v-if="!isCpuMode">
          <span class="job-resource-selector__summary-metric">
            {{ t('training_core.jobSubmit.resources.capacitySummary', '可用 GPU') }}
            <strong :class="{ 'is-available': selectedFreeGpuCount > 0 }">{{ selectedFreeGpuCount }}</strong>
            <span class="job-resource-selector__summary-sep">/</span>
            <span>{{ t('training_core.jobSubmit.resources.totalLabel', '总计') }}</span>
            <strong>{{ selectedTotalGpuCount }}</strong>
          </span>
        </template>
        <template v-else>
          <span class="job-resource-selector__summary-metric">
            {{ t('training_core.jobSubmit.resources.cpuCapacitySummary', '可用 CPU 节点') }}
            <strong :class="{ 'is-available': cpuNodes > 0 }">{{ cpuNodes }}</strong>
          </span>
        </template>
      </div>
      <div v-if="!isCpuMode && vendorInventory.length > 0" class="job-resource-selector__summary-tags">
        <v-chip v-for="item in vendorInventory" :key="item.vendor" size="x-small" variant="tonal">
          {{ t('training_core.jobSubmit.resources.vendorInventory', '{vendor}：可用 {free} / 共 {total}', { vendor: item.vendor, free: item.free, total: item.total }) }}
        </v-chip>
      </div>
    </section>

    <!-- 5. 按型号汇总的 GPU 库存表 -->
    <section v-if="!isCpuMode && modelInventory.length > 0" class="job-resource-selector__model-inventory">
      <v-table density="compact" class="job-resource-selector__model-table">
        <thead>
          <tr>
            <th scope="col">{{ t('training_core.jobSubmit.resources.vendor', 'GPU 厂商') }}</th>
            <th scope="col">{{ t('training_core.jobSubmit.resources.model', 'GPU 型号') }}</th>
            <th scope="col">{{ t('training_core.jobSubmit.resources.memory', '单卡显存') }}</th>
            <th scope="col" class="text-right">{{ t('training_core.jobSubmit.resources.capacity', '空闲 / 总数') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in modelInventory" :key="item.key">
            <td>{{ item.vendor }}</td>
            <td class="job-resource-selector__model">{{ item.model }}</td>
            <td class="job-resource-selector__mono">{{ item.memoryLabel }}</td>
            <td class="text-right job-resource-selector__mono">{{ item.free }} / {{ item.total }}</td>
          </tr>
        </tbody>
      </v-table>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, useId } from 'vue'
import { matchesCompute, matchesComputeTotal, matchingGpuCapacity, matchingNodeGpuCapacity, nodeCpuArchitecture, nodeCpuModel } from '../composables/matchingGpuCapacity.ts'
import type { ClusterCapacitySnapshot, JobResourceSelection, SelectedJobNode } from '../types/jobResources.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface VendorOption {
  title: string
  value: string
}

interface VendorInventory {
  vendor: string
  free: number
  total: number
}

interface ModelInventoryRow {
  key: string
  vendor: string
  model: string
  memoryLabel: string
  free: number
  total: number
}

const props = defineProps<{
  modelValue: JobResourceSelection
  capacity: ClusterCapacitySnapshot
  loading?: boolean
  resourceError?: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: JobResourceSelection]
}>()

const { t } = useTrainingI18n()
const cpuNodeGroup = useId()
const isCpuMode = computed(() => props.modelValue.kind === 'cpu')
const nodeListLabel = computed(() => t('training_core.jobSubmit.resources.nodes', '节点'))
const selectedNodes = computed(() => new Map((props.modelValue.nodes || []).map(node => [node.nodeId, node])))
const cpuArchitectureOptions = computed(() => [
  { title: t('training_core.jobSubmit.resources.anyGpuModel', '不限'), value: '' },
  ...[...new Set(props.capacity.by_node.map(nodeCpuArchitecture).filter(Boolean))]
    .sort().map(arch => ({ title: arch, value: arch })),
])
const cpuModelOptions = computed(() => [
  { title: t('training_core.jobSubmit.resources.anyGpuModel', '不限型号'), value: '' },
  ...[...new Set(props.capacity.by_node.map(nodeCpuModel).filter(Boolean))]
    .sort().map(model => ({ title: model, value: model })),
])
const nodeOptions = computed(() => props.capacity.by_node.flatMap(node => {
  if (!node.node_uuid) return []
  return [{
    node: { ...node, node_uuid: node.node_uuid },
    ...matchingNodeGpuCapacity(node, props.modelValue),
    computeAvailable: isCpuMode.value ? matchesCompute(node, props.modelValue) : matchesComputeTotal(node, props.modelValue),
    gpuModels: [...new Set((node.devices || []).map(device => device.model).filter(Boolean))].join(' / '),
  }]
}))
const cpuNodes = computed(() => Math.max(0, Number(props.capacity.cpu_nodes || 0)))
const lowGpuMemorySelection = computed(() => {
  if (isCpuMode.value || !props.modelValue.vendor) return false
  const memories = props.capacity.by_node.flatMap(node => {
    if (props.modelValue.manualNodes && (!node.node_uuid || !selectedNodes.value.has(node.node_uuid))) return []
    return (node.devices || [])
      .filter(device => device.vendor.toLowerCase() === props.modelValue.vendor.toLowerCase()
        && (!props.modelValue.gpuModel || device.model === props.modelValue.gpuModel))
      .map(device => Number(device.memory_gb))
  }).filter(memory => Number.isFinite(memory) && memory > 0)
  return memories.length > 0 && Math.min(...memories) <= 8
})
const vendorInventory = computed<VendorInventory[]>(() => {
  const vendors = new Set([
    ...Object.keys(props.capacity.total_gpus_by_vendor || {}),
    ...Object.keys(props.capacity.free_gpus_by_vendor || {}),
  ])
  return Array.from(vendors)
    .sort()
    .map(vendor => ({
      vendor,
      free: Math.max(0, Number(props.capacity.free_gpus_by_vendor?.[vendor] || 0)),
      total: Math.max(0, Number(props.capacity.total_gpus_by_vendor?.[vendor] || 0)),
    }))
})
const vendorOptions = computed<VendorOption[]>(() => (
  vendorInventory.value.map(item => ({
    title: t('training_core.jobSubmit.resources.vendorOption', '{vendor} · 可用 {count}', { vendor: item.vendor, count: item.free }),
    value: item.vendor,
  }))
))
const gpuModelLabel = computed(() => t('training_core.jobSubmit.resources.gpuModel', 'GPU 型号'))
const gpuModelOptions = computed<VendorOption[]>(() => {
  const models = new Set(props.capacity.by_node.flatMap(node => (node.devices || [])
    .filter(device => device.model && device.vendor.toLowerCase() === props.modelValue.vendor.toLowerCase())
    .map(device => device.model)))
  return [
    { title: t('training_core.jobSubmit.resources.anyGpuModel', '不限型号'), value: '' },
    ...Array.from(models).sort().map(model => ({ title: model, value: model })),
  ]
})
const matchingCapacity = computed(() => matchingGpuCapacity(props.capacity, props.modelValue))
const selectedFreeGpuCount = computed(() => matchingCapacity.value.free)
const selectedTotalGpuCount = computed(() => matchingCapacity.value.total)
const selectionAvailable = computed(() => (
  isCpuMode.value
    ? cpuNodes.value >= 1
    : Boolean(props.modelValue.vendor) && matchingCapacity.value.maxTotalPerNode >= 1
))
const willQueue = computed(() => props.modelValue.manualNodes
  ? (props.modelValue.nodes || []).some(selected => {
    const node = nodeOptions.value.find(option => option.node.node_uuid === selected.nodeId)
    return node && node.total >= selected.gpuCount && node.free < selected.gpuCount
  })
  : matchingCapacity.value.maxTotalPerNode >= props.modelValue.gpuCount
    && matchingCapacity.value.maxFreePerNode < props.modelValue.gpuCount)
const gpuCountMaximum = computed(() => matchingCapacity.value.maxTotalPerNode)
const gpuCountOptions = computed<SelectOption[]>(() => Array.from(
  { length: Math.max(0, gpuCountMaximum.value) },
  (_, index) => ({
    title: t('training_core.jobSubmit.resources.gpuCountOption', '{count} 张', { count: index + 1 }),
    value: index + 1,
  }),
))
const modelInventory = computed<ModelInventoryRow[]>(() => {
  const rows = new Map<string, ModelInventoryRow>()
  const unknownValue = t('training_core.jobSubmit.resources.unknownValue', '—')
  for (const node of props.capacity.by_node || []) {
    const devices = Array.isArray(node.devices) ? node.devices : []
    for (const device of devices) {
      const vendor = device.vendor || unknownValue
      const model = device.model || unknownValue
      const memoryLabel = formatMemory(Number(device.memory_gb || 0))
      const key = `${vendor}:${model}:${memoryLabel}`
      const current = rows.get(key) || { key, vendor, model, memoryLabel, free: 0, total: 0 }
      current.total += 1
      if (!device.busy) current.free += 1
      rows.set(key, current)
    }
  }
  return Array.from(rows.values()).sort((left, right) => (
    left.vendor.localeCompare(right.vendor)
      || left.model.localeCompare(right.model)
  ))
})

interface SelectOption {
  title: string
  value: number
}

function formatMemory(value: number): string {
  if (!Number.isFinite(value) || value <= 0) {
    return t('training_core.jobSubmit.resources.unknownValue', '—')
  }
  const rounded = Math.round(value * 10) / 10
  return t('training_core.jobSubmit.resources.memoryValue', '{count} GB', {
    count: Number.isInteger(rounded) ? rounded : rounded.toFixed(1),
  })
}

function emitSelection(next: JobResourceSelection): void {
  emit('update:modelValue', next)
}

function updateKind(kind: JobResourceSelection['kind']): void {
  if (kind === props.modelValue.kind) return
  // 切换资源类型时重置数量与显存约束；CPU 档位固定单节点执行槽。
  emitSelection({
    ...props.modelValue,
    kind,
    gpuCount: 1,
    minMemoryGb: 0,
    nodes: [],
  })
}

function updateVendor(vendor: string): void {
  updateGpuConstraints({ vendor, gpuModel: '' })
}

function updateGpuModel(gpuModel: string): void {
  updateGpuConstraints({ gpuModel })
}

function updateGpuConstraints(constraints: Partial<JobResourceSelection>): void {
  const selection = { ...props.modelValue, ...constraints }
  const { maxTotalPerNode } = matchingGpuCapacity(props.capacity, selection)
  emitSelection({ ...selection, gpuCount: Math.max(1, Math.min(selection.gpuCount, maxTotalPerNode)) })
}

function updateGpuCount(value: number): void {
  if (!selectionAvailable.value) return
  emitSelection({
    ...props.modelValue,
    gpuCount: Math.max(1, Math.min(Math.round(value), gpuCountMaximum.value)),
  })
}

function updateMinMemory(value: string | number | null): void {
  const parsed = Number(value || 0)
  const minMemoryGb = Number.isFinite(parsed) && parsed > 0 ? Math.min(Math.floor(parsed), 1_000_000) : 0
  updateGpuConstraints({ minMemoryGb })
}

function toggleNode(nodeId: string, event: Event): void {
  const nodes = isCpuMode.value ? [] : (props.modelValue.nodes || []).filter(node => node.nodeId !== nodeId)
  if ((event.currentTarget as HTMLInputElement).checked) nodes.push({ nodeId, gpuCount: 1 })
  emitSelection({ ...props.modelValue, nodes })
}

function updateNodeCount(nodeId: string, event: Event): void {
  const gpuCount = Number((event.currentTarget as HTMLSelectElement).value)
  const nodes = (props.modelValue.nodes || []).map(node => node.nodeId === nodeId ? { nodeId, gpuCount } : node)
  emitSelection({ ...props.modelValue, nodes })
}

function updateCompute(field: 'cpuCores' | 'memoryGib', value: string | number | null): void {
  emitSelection({ ...props.modelValue, [field]: value === '' || value === null ? undefined : Number(value) })
}
</script>

<style scoped>
.job-resource-selector {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.job-resource-selector__nodes {
  border: thin solid rgba(var(--v-theme-on-surface), .16);
  border-radius: 8px;
  max-block-size: 20rem;
  max-inline-size: 100%;
  overflow: auto;
}

.job-resource-selector__nodes table {
  border-collapse: separate;
  border-spacing: 0;
  font-size: .875rem;
  inline-size: 100%;
  text-align: start;
}

.job-resource-selector__nodes th,
.job-resource-selector__nodes td {
  border-block-end: thin solid rgba(var(--v-theme-on-surface), .12);
  padding: 10px 12px;
  white-space: nowrap;
}

.job-resource-selector__nodes thead th {
  background: rgb(var(--v-theme-surface));
  inset-block-start: 0;
  position: sticky;
  z-index: 2;
}

.job-resource-selector__nodes tbody th {
  background: rgb(var(--v-theme-surface));
  inset-inline-start: 0;
  position: sticky;
  z-index: 1;
}

.job-resource-selector__node-name {
  align-items: center;
  display: inline-flex;
  gap: 8px;
}

.job-resource-selector__nodes select {
  border: thin solid rgba(var(--v-theme-on-surface), .35);
  border-radius: 4px;
  padding: 4px 20px 4px 8px;
}

.job-resource-selector__tiers {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.job-resource-selector__tier {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 14px;
  border-radius: var(--sm-radius, 8px);
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.2));
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  text-align: left;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.job-resource-selector__tier:hover:not(:disabled) {
  border-color: rgba(var(--v-theme-primary), 0.5);
  background: rgba(var(--v-theme-primary), 0.03);
}

.job-resource-selector__tier--active {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.06);
  box-shadow: inset 0 0 0 1px rgba(var(--v-theme-primary), 0.25);
}

.job-resource-selector__tier:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.job-resource-selector__tier-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.job-resource-selector__tier-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.job-resource-selector__tier-title strong {
  font-size: 14px;
  font-weight: 700;
  line-height: 1.3;
}

.job-resource-selector__tier-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  background: rgba(var(--v-theme-surface-variant), 0.55);
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.job-resource-selector__tier--active .job-resource-selector__tier-icon {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.job-resource-selector__tier-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.job-resource-selector__tier-badge--ok {
  background: rgba(var(--v-theme-success), 0.12);
  color: rgb(var(--v-theme-success));
}

.job-resource-selector__tier-badge--empty {
  background: rgba(var(--v-theme-surface-variant), 0.65);
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.job-resource-selector__tier-desc {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.45;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.job-resource-selector__alert {
  border-radius: var(--sm-radius, 8px);
}

.job-resource-selector__alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.job-resource-selector__grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 170px), 1fr));
  gap: 14px;
  align-items: start;
}

.job-resource-selector__grid--compute {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

@media (max-width: 600px) {
  .job-resource-selector__grid--compute {
    grid-template-columns: minmax(0, 1fr);
  }
}

.job-resource-selector__field {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.job-resource-selector__field label {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.35;
  color: rgba(var(--v-theme-on-surface), 0.84);
}

.job-resource-selector__field label span {
  margin-left: 2px;
  color: rgb(var(--v-theme-error));
}

.job-resource-selector__summary-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: var(--sm-radius, 8px);
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.job-resource-selector__summary-main {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.job-resource-selector__summary-label {
  font-size: 12px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.job-resource-selector__summary-metric {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.82);
}

.job-resource-selector__summary-metric strong {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 14px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: rgb(var(--v-theme-on-surface));
}

.job-resource-selector__summary-metric strong.is-available {
  color: rgb(var(--v-theme-primary));
}

.job-resource-selector__summary-sep {
  color: rgba(var(--v-theme-on-surface), 0.4);
}

.job-resource-selector__summary-tags {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.job-resource-selector__model-table {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  overflow: hidden;
}

.job-resource-selector__model-table :deep(th) {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
}

.job-resource-selector__model-table :deep(td) {
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
}

.job-resource-selector__model-table :deep(tbody tr:hover) {
  background: rgba(var(--v-theme-primary), 0.04);
}

.job-resource-selector__model {
  max-width: 200px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.job-resource-selector__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-variant-numeric: tabular-nums;
}

@media (max-width: 720px) {
  .job-resource-selector__tiers,
  .job-resource-selector__grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 600px) {
  .job-resource-selector__model-table :deep(th),
  .job-resource-selector__model-table :deep(td) {
    padding-inline: 8px;
  }
}
</style>
