<template>
  <v-card
    variant="outlined"
    class="training-job-submit-summary"
    :aria-label="t('training_core.jobSubmit.submissionSummary.ariaLabel', '训练任务提交摘要')"
  >
    <v-card-title class="training-job-submit-summary__title">
      <span>{{ t('training_core.jobSubmit.submissionSummary.title', '提交摘要') }}</span>
      <v-chip
        :color="ready ? 'success' : 'warning'"
        size="small"
        variant="tonal"
      >
        <v-icon :icon="ready ? 'mdi-check-circle' : 'mdi-alert-circle-outline'" start />
        {{ ready
          ? t('training_core.jobSubmit.submissionSummary.ready', '可提交')
          : t('training_core.jobSubmit.submissionSummary.incomplete', '待补全') }}
      </v-chip>
    </v-card-title>

    <v-card-text class="training-job-submit-summary__body">
      <section class="training-job-submit-summary__section">
        <h2 class="training-job-submit-summary__section-title">
          {{ t('training_core.jobSubmit.submissionSummary.reproducibility', '可复现来源') }}
        </h2>
        <dl class="training-job-submit-summary__list">
          <div class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.selection.environment', '环境') }}</dt>
            <dd :class="{ 'training-job-submit-summary__value--muted': isPendingValue(environmentLabel) }">{{ environmentLabel }}</dd>
          </div>
          <div class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.selection.datasets', '数据集') }}</dt>
            <dd :class="{ 'training-job-submit-summary__value--muted': isPendingValue(datasetLabel) }">{{ datasetLabel }}</dd>
          </div>
          <div v-if="secretCount > 0" class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.submissionSummary.credentials', '凭证引用') }}</dt>
            <dd>{{ t('training_core.jobSubmit.submissionSummary.credentialCount', '{count} 项', { count: secretCount }) }}</dd>
          </div>
        </dl>
      </section>

      <v-divider />

      <section class="training-job-submit-summary__section">
        <h2 class="training-job-submit-summary__section-title">
          {{ t('training_core.jobSubmit.submissionSummary.resources', '资源检查') }}
        </h2>
        <dl class="training-job-submit-summary__list">
          <div class="training-job-submit-summary__row">
            <dt>{{ resourceKindLabel }}</dt>
            <dd>{{ gpuRequestLabel }}</dd>
          </div>
          <div v-if="manualNodes" class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.resources.nodes', '节点') }}</dt>
            <dd>{{ nodeLabels?.join('、') || t('training_core.jobSubmit.selection.pending', '待选择') }}</dd>
          </div>
          <div v-if="cpuCores && memoryGib" class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.resources.computePerNode', '每节点规格') }}</dt>
            <dd>{{ cpuCores }} vCPU · {{ memoryGib }} GiB</dd>
          </div>
          <div v-if="cpuArchitecture" class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.resources.cpuArchitecture', 'CPU 架构') }}</dt>
            <dd>{{ cpuArchitecture }}</dd>
          </div>
          <div v-if="cpuModel" class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.resources.cpuModel', 'CPU 型号') }}</dt>
            <dd>{{ cpuModel }}</dd>
          </div>
          <div v-if="!isCpuMode" class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.resources.minMemory', '最低显存 GiB（可选）') }}</dt>
            <dd>{{ minMemoryLabel }}</dd>
          </div>
          <div class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.submissionSummary.matchingCapacity', '约束可用') }}</dt>
            <dd>{{ capacityLabel }}</dd>
          </div>
          <div class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.fields.maxRuntime', '最大运行时长') }}</dt>
            <dd>{{ runtimeLabel }}</dd>
          </div>
          <div class="training-job-submit-summary__row">
            <dt>{{ t('training_core.jobSubmit.fields.priority', '优先级') }}</dt>
            <dd>{{ priorityLabel }}</dd>
          </div>
        </dl>
      </section>

      <p
        v-if="ready || !visibleBlockers.length"
        class="training-job-submit-summary__hint text-caption text-medium-emphasis"
      >
        {{ ready
          ? t('training_core.jobSubmit.submissionSummary.readyHint', '配置完整，可提交训练任务。')
          : incompleteHint }}
      </p>

      <div class="training-job-submit-summary__capacity-check" :class="{ 'training-job-submit-summary__capacity-check--ready': capacityReady }">
        <div class="training-job-submit-summary__capacity-heading">
          <span>
            <v-icon :icon="capacityReady ? 'mdi-check-circle' : 'mdi-alert-circle-outline'" size="18" start />
            {{ capacityReady
              ? t('training_core.jobSubmit.submissionSummary.capacityReady', '资源满足')
              : t('training_core.jobSubmit.submissionSummary.capacityPending', '调度检查') }}
          </span>
          <strong>{{ capacityDetail }}</strong>
        </div>
        <v-progress-linear
          v-if="!isCpuMode && !loadingCapacity && !resourceInvalid"
          :model-value="capacityProgress"
          :color="capacityReady ? 'primary' : 'warning'"
          height="6"
          rounded
          :aria-label="t('training_core.jobSubmit.submissionSummary.capacityProgressAria', 'GPU 请求占用当前空闲容量')"
        />
        <p>{{ loadingCapacity ? t('training_core.jobSubmit.submissionSummary.capacityLoading', '正在读取当前容量…') : capacityHint }}</p>
      </div>

      <div
        v-if="!ready && visibleBlockers.length"
        id="training-job-submit-summary-blockers"
        class="training-job-submit-summary__blockers"
        role="status"
        aria-live="polite"
      >
        <div class="training-job-submit-summary__blockers-title">
          <v-icon icon="mdi-alert-circle-outline" size="16" start />
          <span>{{ t('training_core.jobSubmit.validation.blockedTitle', '还不能提交，请先完成：') }}</span>
        </div>
        <ul class="training-job-submit-summary__blockers-list">
          <li v-for="reason in visibleBlockers" :key="reason">{{ reason }}</li>
        </ul>
      </div>

      <v-btn
        data-help-id="training.job.submit.confirm"
        type="submit"
        color="primary"
        variant="flat"
        rounded="lg"
        size="large"
        block
        prepend-icon="mdi-send"
        class="training-job-submit-summary__submit-btn rounded-lg"
        :aria-describedby="!ready && visibleBlockers.length ? 'training-job-submit-summary-blockers' : undefined"
        :loading="submitting"
        :disabled="!ready"
      >{{ t('training_core.jobSubmit.actions.submit', '提交任务') }}</v-btn>
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{
  projectLabel: string
  experimentLabel: string
  environmentLabel: string
  datasetLabel: string
  /** 'gpu'（按设备匹配空闲卡）| 'cpu'（单节点执行槽，不占设备）。 */
  resourceKind?: 'gpu' | 'cpu'
  gpuCount: number
  vendor: string
  gpuModel?: string
  minMemoryGb: number
  freeGpus: number
  totalGpus: number
  maxFreeGpusPerNode?: number
  cpuNodes?: number
  nodeLabels?: string[]
  manualNodes?: boolean
  manualNodesReady?: boolean
  resourceInvalid?: boolean
  resourceError?: string
  cpuCores?: number
  memoryGib?: number
  cpuModel?: string
  cpuArchitecture?: string
  runtimeLabel: string
  priorityLabel: string
  secretCount: number
  ready: boolean
  blockers?: string[]
  loadingCapacity?: boolean
  submitting?: boolean
}>()

const { t } = useTrainingI18n()

const visibleBlockers = computed(() => (props.blockers ?? []).filter(item => Boolean(item && item.trim())))

const isCpuMode = computed(() => props.resourceKind === 'cpu')
const pendingLabel = computed(() => t('training_core.jobSubmit.selection.pending', '待选择'))
const optionalLabel = computed(() => t('training_core.jobSubmit.selection.optional', '可选'))
function isPendingValue(value: string): boolean {
  return !value || value === pendingLabel.value || value === optionalLabel.value
}
const cpuNodeCount = computed(() => props.cpuNodes ?? 0)
const incompleteHint = computed(() => isCpuMode.value
  ? t('training_core.jobSubmit.submissionSummary.cpuIncompleteHint', '请检查环境、入口命令和节点可用性。')
  : t('training_core.jobSubmit.submissionSummary.incompleteHint', '请先补全环境和可用 GPU 约束。'))

const resourceKindLabel = computed(() => (isCpuMode.value
  ? t('training_core.jobSubmit.submissionSummary.cpuKind', '资源类型')
  : t('training_core.jobSubmit.fields.gpuCount', 'GPU 数量')))

const gpuRequestLabel = computed(() => {
  if (isCpuMode.value) {
    return t('training_core.jobSubmit.submissionSummary.cpuRequest', 'CPU · 单节点')
  }
  return props.vendor
    ? t('training_core.jobSubmit.submissionSummary.gpuRequest', '{count} 张 · {vendor}', {
      count: props.gpuCount,
      vendor: props.gpuModel || props.vendor,
    })
    : t('training_core.jobSubmit.selection.pending', '待选择')
})

const minMemoryLabel = computed(() => props.minMemoryGb > 0
  ? t('training_core.jobSubmit.submissionSummary.minMemoryValue', '{count} GiB', { count: props.minMemoryGb })
  : t('training_core.jobSubmit.submissionSummary.noMinMemory', '未限定'))

const cpuCapacityLabel = computed(() => t(
  'training_core.jobSubmit.submissionSummary.cpuCapacityValue',
  '{count} 台节点可用',
  { count: cpuNodeCount.value },
))
const capacityLabel = computed(() => isCpuMode.value
  ? cpuCapacityLabel.value
  : t('training_core.jobSubmit.submissionSummary.capacityValue', '{free} / {total} 可用', {
    free: props.freeGpus,
    total: props.totalGpus,
  }))
const capacityReady = computed(() => !props.loadingCapacity && !props.resourceInvalid && (props.manualNodes
  ? Boolean(props.manualNodesReady)
  : isCpuMode.value
  ? cpuNodeCount.value >= 1
  : Boolean(props.vendor)
    && props.freeGpus > 0
    && props.gpuCount > 0
    && (props.maxFreeGpusPerNode ?? props.freeGpus) >= props.gpuCount
))
const capacityProgress = computed(() => props.freeGpus > 0
  ? Math.min(100, Math.round((props.gpuCount / props.freeGpus) * 100))
  : 0)
const capacityDetail = computed(() => props.loadingCapacity || props.resourceInvalid ? '' : isCpuMode.value
  ? t('training_core.jobSubmit.submissionSummary.cpuNodesRequested', '需要 1 台节点')
  : t(
    capacityReady.value
      ? 'training_core.jobSubmit.submissionSummary.capacityRequest'
      : 'training_core.jobSubmit.submissionSummary.capacityUnavailable',
    capacityReady.value ? '{requested} / {free} 张空闲 GPU 将被请求' : '当前空闲 {free} 张 GPU',
    { requested: props.gpuCount, free: props.freeGpus },
  ))
const capacityHint = computed(() => {
  if (props.resourceInvalid && props.resourceError) return props.resourceError
  if (isCpuMode.value) {
    return capacityReady.value
      ? t('training_core.jobSubmit.submissionSummary.cpuCapacityReadyHint', '任务将使用其中 1 台节点。')
      : t('training_core.jobSubmit.submissionSummary.cpuCapacityPendingHint', '当前没有可运行 CPU 任务的节点。')
  }
  if (props.manualNodes && !capacityReady.value) {
    return t('training_core.jobSubmit.resources.nodeSelectionUnavailable', '请选择满足规格的节点。')
  }
  return capacityReady.value
    ? t('training_core.jobSubmit.submissionSummary.capacityReadyHint', '当前可用 GPU 满足任务需求。')
    : t('training_core.jobSubmit.submissionSummary.capacityPendingHint', '当前没有单个节点满足所选 GPU 规格。')
})
</script>

<style scoped>
.training-job-submit-summary__title {
  align-items: center;
  display: flex;
  font-size: 1rem;
  gap: 8px;
  justify-content: space-between;
}

.training-job-submit-summary__body {
  display: grid;
  gap: 16px;
}

.training-job-submit-summary__section {
  display: grid;
  gap: 10px;
}

.training-job-submit-summary__section-title {
  color: rgb(var(--v-theme-on-surface));
  font-size: .875rem;
  font-weight: 650;
  margin: 0;
}

.training-job-submit-summary__list {
  display: grid;
  gap: 10px;
  margin: 0;
}

.training-job-submit-summary__row {
  align-items: start;
  display: grid;
  gap: 12px;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr);
}

.training-job-submit-summary__row dt {
  color: rgba(var(--v-theme-on-surface), .62);
  font-size: .8125rem;
}

.training-job-submit-summary__row dd {
  color: rgb(var(--v-theme-on-surface));
  font-size: .8125rem;
  font-weight: 550;
  margin: 0;
  overflow-wrap: anywhere;
  text-align: right;
}

.training-job-submit-summary__row dd.training-job-submit-summary__value--muted {
  color: rgba(var(--v-theme-on-surface), .48);
  font-weight: 450;
}

.training-job-submit-summary__hint {
  margin: 0;
}

.training-job-submit-summary__blockers {
  background: rgba(var(--v-theme-warning), .08);
  border-left: 3px solid rgb(var(--v-theme-warning));
  border-radius: 6px;
  display: grid;
  gap: 6px;
  padding: 10px 12px;
}

.training-job-submit-summary__blockers-title {
  align-items: center;
  color: rgb(var(--v-theme-on-surface));
  display: flex;
  font-size: .8125rem;
  font-weight: 600;
}

.training-job-submit-summary__blockers-title .v-icon {
  color: rgb(var(--v-theme-warning));
}

.training-job-submit-summary__blockers-list {
  color: rgba(var(--v-theme-on-surface), .78);
  display: grid;
  font-size: .75rem;
  gap: 4px;
  margin: 0;
  padding-left: 18px;
}

.training-job-submit-summary__capacity-check {
  display: grid;
  gap: 8px;
  padding: 12px;
  border-left: 3px solid rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), .06);
  border-radius: 6px;
}

.training-job-submit-summary__capacity-check--ready {
  border-left-color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), .06);
}

.training-job-submit-summary__capacity-heading {
  display: grid;
  gap: 5px;
}

.training-job-submit-summary__capacity-heading > span {
  align-items: center;
  color: rgb(var(--v-theme-on-surface));
  display: flex;
  font-size: .875rem;
  font-weight: 650;
}

.training-job-submit-summary__capacity-heading > span .v-icon {
  color: rgb(var(--v-theme-warning));
}

.training-job-submit-summary__capacity-check--ready .training-job-submit-summary__capacity-heading > span .v-icon {
  color: rgb(var(--v-theme-success));
}

.training-job-submit-summary__capacity-heading strong,
.training-job-submit-summary__capacity-check p {
  color: rgba(var(--v-theme-on-surface), .7);
  font-size: .75rem;
  font-weight: 500;
  margin: 0;
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
