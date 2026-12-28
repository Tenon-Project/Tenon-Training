<template>
  <v-container fluid class="training-pipeline-list pa-0">
    <header class="training-pipeline-list__header">
      <div>
        <div class="training-pipeline-list__breadcrumb">{{ t('training_core.pipelines.breadcrumb', '训练项目 / 流水线') }}</div>
        <h1>{{ t('training_core.pipelines.title', '流水线') }}</h1>
      </div>
      <div class="training-pipeline-list__header-actions">
        <v-btn v-if="canWrite" color="primary" prepend-icon="mdi-plus" @click="openCreate">
          {{ t('training_core.pipelines.create', '创建流水线') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" class="mb-4">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn v-if="loadErrorRetryable" variant="text" color="error" :loading="loading" @click="load">{{ t('training_core.pipelines.retry', '重试') }}</v-btn>
      </div>
    </v-alert>
    <v-alert v-if="actionError" type="error" variant="tonal" class="mb-4">{{ actionError }}</v-alert>
    <v-alert v-if="navigationError" type="error" variant="tonal" class="mb-4">{{ navigationError }}</v-alert>

    <section class="training-pipeline-list__card">
      <PipelineListToolbar v-model:search="search" v-model:state="stateFilter" v-model:trigger="triggerFilter" v-model:owner="ownerFilter"
        :state-options="stateOptions" :trigger-options="triggerOptions" :owner-options="ownerOptions" :loading="loading" @refresh="load" />

      <div v-if="loading" class="training-pipeline-list__loading pa-4" role="status">
        <v-skeleton-loader type="table-row@5" class="w-100" />
      </div>
      <div v-else-if="!filteredPipelines.length" class="training-pipeline-list__empty">
        <StateIllustration :name="search || stateFilter !== 'all' || triggerFilter !== 'all' || ownerFilter !== 'all' ? 'no-search-results' : 'no-pipelines'" :width="152" />
        <strong>{{ search || stateFilter !== 'all' || triggerFilter !== 'all' || ownerFilter !== 'all' ? t('training_core.pipelines.noMatches', '没有匹配的流水线') : t('training_core.pipelines.noPipelines', '暂无流水线') }}</strong>
        <span>{{ search || stateFilter !== 'all' || triggerFilter !== 'all' || ownerFilter !== 'all' ? t('training_core.pipelines.noMatchesHint', '调整搜索或状态筛选后重试。') : t('training_core.pipelines.emptyHint', '创建流水线后，真实步骤、运行记录和校验结果会显示在这里。') }}</span>
      </div>

      <div v-else>
        <div class="training-pipeline-list__table-wrap">
          <div class="training-pipeline-list__table" role="table" :aria-label="t('training_core.pipelines.tableAriaLabel', '流水线列表')">
          <div class="training-pipeline-list__row training-pipeline-list__row--heading" role="row">
            <span role="columnheader">{{ t('training_core.pipelines.name', '流水线') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.version', '版本') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.state', '状态') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.stepCount', '节点数') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.triggerMode', '触发方式') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.latestRun', '最近运行') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.result', '最近结果') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.owner', '负责人') }}</span>
            <span role="columnheader">{{ t('training_core.pipelines.updatedAt', '更新时间') }}</span>
            <span role="columnheader">{{ t('training_core.common.actions.actions', '操作') }}</span>
          </div>
          <div
            v-for="item in filteredPipelines"
            :key="item.pipeline_id"
            class="training-pipeline-list__row"
            :class="{ 'training-pipeline-list__row--selected': selectedItem?.pipeline_id === item.pipeline_id }"
            role="row"
            tabindex="0"
            @click="openPipeline(item)"
            @keydown.enter="openPipeline(item)"
          >
            <span class="training-pipeline-list__name-cell" role="cell">
              <strong>{{ item.name }}</strong>
              <small>{{ item.description || t('training_core.pipelines.noDescription', '无描述') }}</small>
            </span>
            <span role="cell">v{{ item.version }}</span>
            <span role="cell"><v-chip size="small" :color="stateColor(pipelineState(item))" variant="tonal">{{ stateLabel(pipelineState(item)) }}</v-chip></span>
            <span role="cell">{{ item.step_count }}</span>
            <span role="cell"><v-icon icon="mdi-cursor-default-click-outline" size="16" /> {{ triggerLabel(item.trigger_mode) }}</span>
            <span role="cell" class="training-pipeline-list__date">{{ formatDateTime(item.latest_run_at) }}</span>
            <span role="cell" class="training-pipeline-list__result"><v-icon :icon="runIcon(item.latest_run_state)" size="16" :color="runColor(item.latest_run_state)" />{{ runStateLabel(item.latest_run_state) }}</span>
            <span role="cell" class="training-pipeline-list__truncate">{{ item.owner_name || t('training_core.pipelines.none', '—') }}</span>
            <span role="cell" class="training-pipeline-list__date">{{ formatDateTime(item.updated_at || item.created_at) }}</span>
            <div role="cell" class="training-pipeline-list__row-actions">
              <PipelineRowActions :can-write="canWrite" :can-run="canRun" :busy="actionBusyId !== ''" :ready-to-run="item.ready_to_run"
                @details="openPipeline(item)" @run="openRunDialog(item)" @delete="deletePipeline(item)" />
            </div>
          </div>
        </div>
        </div>
        <div class="training-pipeline-list__mobile-list">
          <article
            v-for="item in filteredPipelines"
            :key="`mobile-${item.pipeline_id}`"
            class="training-pipeline-list__mobile-item"
            :class="{ 'training-pipeline-list__mobile-item--selected': selectedItem?.pipeline_id === item.pipeline_id }"
            tabindex="0"
            @click="openPipeline(item)"
            @keydown.enter="openPipeline(item)"
          >
            <div class="training-pipeline-list__mobile-heading">
              <div class="training-pipeline-list__mobile-name">
                <v-icon icon="mdi-source-branch" size="20" />
                <div>
                  <strong>{{ item.name }}</strong>
                </div>
              </div>
              <v-chip size="small" :color="stateColor(pipelineState(item))" variant="tonal">{{ stateLabel(pipelineState(item)) }}</v-chip>
            </div>
            <div class="training-pipeline-list__mobile-meta">
              <span>v{{ item.version }}</span>
              <span>{{ t('training_core.pipelines.stepCountValue', { count: item.step_count }) }}</span>
              <span>{{ triggerLabel(item.trigger_mode) }}</span>
            </div>
            <div class="training-pipeline-list__mobile-actions">
              <time>{{ t('training_core.pipelines.updatedValue', { value: formatDateTime(item.updated_at || item.created_at) }) }}</time>
              <PipelineRowActions :can-write="canWrite" :can-run="canRun" :busy="actionBusyId !== ''" :ready-to-run="item.ready_to_run"
                @details="openPipeline(item)" @run="openRunDialog(item)" @delete="deletePipeline(item)" />
            </div>
          </article>
        </div>
      </div>

      <div v-if="!loading && filteredPipelines.length" class="training-pipeline-list__footer">
        <span>{{ t('training_core.pipelines.listSummary', { count: filteredPipelines.length }) }}</span>
      </div>
    </section>

    <v-bottom-sheet v-if="mobileDetailSheet && selectedItem" :model-value="true" class="sm-bottom-sheet" @update:model-value="value => { if (!value) closePipeline() }">
      <div class="sm-bottom-sheet__surface">
      <PipelineDetailPanel
        mobile
        :pipeline="selectedPipeline"
        :pipeline-name="selectedItem.name"
        :runs="runs"
        :loading="detailLoading"
        :runs-loading="runsLoading"
        :error="detailError"
        :runs-error="runsError"
        :error-retryable="detailErrorRetryable"
        :runs-error-retryable="runsErrorRetryable"
        :action-busy="actionBusyId !== ''"
        :can-write="canWrite"
        :can-run="canRun"
        :project-id="props.projectId"
        @close="closePipeline"
        @retry="retryDetail"
        @retry-runs="retryRuns"
        @edit="editSelected"
        @run="selectedItem && openRunDialog(selectedItem)"
      />
      </div>
    </v-bottom-sheet>

    <v-navigation-drawer v-if="!mobileDetailSheet" v-model="detailDrawer" location="right" temporary disable-route-watcher width="560" class="training-pipeline-list__drawer" @update:model-value="value => { if (!value) closePipeline() }">
      <PipelineDetailPanel
        v-if="selectedItem"
        :pipeline="selectedPipeline"
        :pipeline-name="selectedItem.name"
        :runs="runs"
        :loading="detailLoading"
        :runs-loading="runsLoading"
        :error="detailError"
        :runs-error="runsError"
        :error-retryable="detailErrorRetryable"
        :runs-error-retryable="runsErrorRetryable"
        :action-busy="actionBusyId !== ''"
        :can-write="canWrite"
        :can-run="canRun"
        :project-id="props.projectId"
        @close="closePipeline"
        @retry="retryDetail"
        @retry-runs="retryRuns"
        @edit="editSelected"
        @run="selectedItem && openRunDialog(selectedItem)"
      />
    </v-navigation-drawer>

    <v-dialog v-model="showCreate" max-width="780" scrollable>
      <v-card class="training-pipeline-list__create-dialog">
        <v-card-title>{{ t('training_core.pipelines.create', '创建流水线') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="createError" type="error" variant="tonal" class="mb-3">{{ createError }}</v-alert>
          <v-text-field v-model="form.name" :label="t('training_core.pipelines.name', '名称')" variant="outlined" density="comfortable" hide-details="auto" required :error-messages="formErrors.name" />
          <v-textarea v-model="form.description" :label="t('training_core.pipelines.description', '描述')" variant="outlined" density="comfortable" hide-details="auto" rows="2" class="mt-3" />
          <div class="training-pipeline-list__form-heading">
            <h3>{{ t('training_core.pipelines.steps', '步骤') }}</h3>
            <v-btn variant="tonal" size="small" prepend-icon="mdi-plus" @click="addStep">{{ t('training_core.pipelines.addStep', '添加步骤') }}</v-btn>
          </div>
          <div class="training-pipeline-list__form-list">
            <div v-for="(step, index) in form.steps" :key="step.key" class="training-pipeline-list__form-row">
              <v-text-field v-model="step.step_key" :label="t('training_core.pipelines.stepKeyInput', '步骤标识')" variant="outlined" density="comfortable" hide-details="auto" required />
              <v-text-field v-model="step.name" :label="t('training_core.pipelines.stepName', '步骤名')" variant="outlined" density="comfortable" hide-details="auto" required />
              <v-text-field v-model.number="step.retry_limit" :label="t('training_core.pipelines.retryLimit', '重试次数')" type="number" variant="outlined" density="comfortable" hide-details="auto" required />
              <v-btn icon="mdi-delete-outline" color="error" variant="text" size="small" :title="t('training_core.pipelines.removeStep', '移除步骤')" :disabled="form.steps.length === 1" @click="removeStep(index)" />
            </div>
          </div>
          <div class="training-pipeline-list__form-heading training-pipeline-list__form-heading--edges">
            <h3>{{ t('training_core.pipelines.edges', '依赖边') }}</h3>
            <v-btn variant="tonal" size="small" prepend-icon="mdi-plus" @click="addEdge">{{ t('training_core.pipelines.addEdge', '添加边') }}</v-btn>
          </div>
          <div v-if="form.edges.length" class="training-pipeline-list__form-list">
            <div v-for="(edge, index) in form.edges" :key="edge.key" class="training-pipeline-list__form-row training-pipeline-list__form-row--edge">
              <v-text-field v-model="edge.from_step_key" :label="t('training_core.pipelines.fromStep', '源步骤')" variant="outlined" density="comfortable" hide-details="auto" required />
              <v-text-field v-model="edge.to_step_key" :label="t('training_core.pipelines.toStep', '目标步骤')" variant="outlined" density="comfortable" hide-details="auto" required />
              <v-btn icon="mdi-delete-outline" color="error" variant="text" size="small" :title="t('training_core.pipelines.removeEdge', '移除依赖边')" @click="removeEdge(index)" />
            </div>
          </div>
          <div v-else class="training-pipeline-list__form-empty">{{ t('training_core.pipelines.noEdges', '无依赖边') }}</div>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="showCreate = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" :loading="creating" :disabled="!canCreate" @click="createPipeline">{{ t('training_core.common.actions.confirm', '确认') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="runDialogOpen" max-width="520">
      <v-card class="training-pipeline-list__run-dialog">
        <v-card-title>{{ t('training_core.pipelines.runDialogTitle', '触发运行') }}</v-card-title>
        <v-card-text>
          <v-alert v-if="runExperimentsError" type="error" variant="tonal" class="mb-3">{{ runExperimentsError }}</v-alert>
          <v-select
            v-model="runExperimentId"
            :items="runExperimentOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.pipelines.runExperimentLabel', '实验')"
            :placeholder="t('training_core.pipelines.runExperimentPlaceholder', '选择实验')"
            :loading="runExperimentsLoading"
            :error-messages="runExperimentId ? [] : [t('training_core.pipelines.runExperimentRequired', '请选择实验')]"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            class="mb-2"
          />
          <v-alert v-if="!runExperimentsLoading && !runExperimentsError && runExperiments.length === 0" type="info" variant="tonal" density="compact" class="mb-2">
            {{ t('training_core.pipelines.runExperimentsEmpty', '项目中暂无实验，请先创建实验再触发运行。') }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="closeRunDialog">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" :loading="runSubmitting" :disabled="!runExperimentId" @click="confirmRun">{{ t('training_core.common.actions.confirm', '确认') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onBeforeUnmount, onMounted, ref, toRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatDateTime } from './composables/useFormatting.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { isPipelineContractError, parsePipelineList, parsePipelineRunTrigger } from './composables/pipelineParsers.ts'
import PipelineDetailPanel from './components/PipelineDetailPanel.vue'
import PipelineRowActions from './components/PipelineRowActions.vue'
import PipelineListToolbar from './components/PipelineListToolbar.vue'
import { usePipelineListNavigation } from './composables/usePipelineListNavigation.ts'
import { usePipelineListDetails } from './composables/usePipelineListDetails.ts'
import { sameUuid } from './utils/uuid.ts'
import type { PipelineListItem } from './types/pipeline.ts'

interface PipelineListResponse { list?: unknown; maxPage?: number; currentPage?: number }
interface CreateStep { key: number; step_key: string; name: string; retry_limit: number; order_index: number }
interface CreateEdge { key: number; from_step_key: string; to_step_key: string }

const props = defineProps<{ projectId: string }>()
const { apiCall, confirm, hasPermission, showError, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()
const router = useRouter()

const pipelines = ref<PipelineListItem[]>([])
const loading = ref(false)
const listLoaded = ref(false)
const loadError = ref('')
const actionError = ref('')
const navigationError = ref('')
const search = ref('')
const stateFilter = ref('all')
const triggerFilter = ref('all')
const ownerFilter = ref('all')
const selectedItem = ref<PipelineListItem | null>(null)
const detailDrawer = ref(false)
const pipelineDetails = usePipelineListDetails(apiCall, () => selectedItem.value ? { pipelineId: selectedItem.value.pipeline_id, projectId: props.projectId } : null, {
  detail: () => t('training_core.pipelines.detailLoadFailed'),
  runs: () => t('training_core.pipelines.runsLoadFailed'),
  contractHint: () => t('training_core.pipelines.contractMismatchHint', '请联系管理员检查训练插件前后端版本是否一致。'),
})
const {
  detail: selectedPipeline, detailLoading, detailError, detailErrorRetryable,
  runs, runsLoading, runsError, runsErrorRetryable,
} = pipelineDetails
const loadErrorRetryable = ref(true)
const actionBusyId = ref('')
const showCreate = ref(false)
const creating = ref(false)
const createError = ref('')
const formErrors = ref<Record<string, string>>({})
const nextFormKey = ref(2)
const mobileDetailSheet = ref(false)
let mobileMediaQuery: MediaQueryList | null = null

const canWrite = computed(() => hasPermission('plugin.training-core.pipeline.write'))
const canRun = computed(() => hasPermission('plugin.training-core.pipeline.run'))
const stateOptions = computed(() => [
  { title: t('training_core.pipelines.stateAll', '全部状态'), value: 'all' },
  { title: t('training_core.pipelines.valid', '有效'), value: 'valid' },
  { title: t('training_core.pipelines.invalid', '无效'), value: 'invalid' },
  { title: t('training_core.pipelines.pendingConfig', '待配置'), value: 'pending_config' },
  { title: t('training_core.pipelines.running', '运行中'), value: 'running' },
])
const triggerOptions = computed(() => [
  { title: t('training_core.pipelines.triggerAll', '全部触发方式'), value: 'all' },
  { title: t('training_core.pipelines.manual', '手动'), value: 'manual' },
])
const ownerOptions = computed(() => [
  { title: t('training_core.pipelines.ownerAll', '全部负责人'), value: 'all' },
  ...[...new Set(pipelines.value.map(item => item.owner_name).filter(Boolean))]
    .sort((left, right) => left.localeCompare(right))
    .map(owner => ({ title: owner, value: owner })),
])
const form = ref(createInitialForm())
const canCreate = computed(() => canWrite.value && Boolean(form.value.name.trim()) && form.value.steps.length > 0 && form.value.steps.every(step => Boolean(step.step_key.trim()) && Boolean(step.name.trim()) && Number.isInteger(step.retry_limit) && step.retry_limit >= 0))
const filteredPipelines = computed(() => {
  const query = search.value.trim().toLowerCase()
  return pipelines.value.filter(item => {
    const matchesQuery = !query || `${item.name} ${item.description}`.toLowerCase().includes(query)
    const state = pipelineState(item)
    return matchesQuery
      && (stateFilter.value === 'all' || state === stateFilter.value)
      && (triggerFilter.value === 'all' || item.trigger_mode === triggerFilter.value)
      && (ownerFilter.value === 'all' || item.owner_name === ownerFilter.value)
  })
})

function createInitialForm() {
  return {
    name: '',
    description: '',
    steps: [{ key: 1, step_key: 'train', name: t('training_core.pipelines.defaultStepName', '训练'), retry_limit: 0, order_index: 0 }] as CreateStep[],
    edges: [] as CreateEdge[],
  }
}

function updateMobileDetailViewport(): void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  mobileDetailSheet.value = window.matchMedia('(max-width: 959px)').matches
  detailDrawer.value = !mobileDetailSheet.value && selectedItem.value !== null
}

let scope = 0
let listSerial = 0
let experimentSerial = 0

async function load(): Promise<void> {
  const serial = ++listSerial
  listLoaded.value = false
  loading.value = true
  loadError.value = ''
  loadErrorRetryable.value = true
  try {
    const data = await apiCall<PipelineListResponse>(client => client.get<PipelineListResponse>(trainingEndpoints.pipelines.list(props.projectId)), { silent: true })
    if (serial !== listSerial) return
    const rows = parsePipelineList(data)
    if (rows.some(row => !sameUuid(row.project_id, props.projectId))) throw new Error('pipeline-project-mismatch')
    pipelines.value = rows
  } catch (reason: unknown) {
    if (serial !== listSerial) return
    pipelines.value = []
    if (isPipelineContractError(reason)) {
      const hint = t('training_core.pipelines.contractMismatchHint', '请联系管理员检查训练插件前后端版本是否一致。')
      loadError.value = `${reason.message}（${hint}）`
      loadErrorRetryable.value = false
    } else {
      loadError.value = t('training_core.pipelines.loadFailed', '流水线列表加载失败，请重试')
      loadErrorRetryable.value = true
    }
  } finally {
    if (serial === listSerial) {
      loading.value = false
      listLoaded.value = true
    }
  }
}

async function selectPipeline(item: PipelineListItem): Promise<void> {
  navigationError.value = ''
  pipelineDetails.clear()
  selectedItem.value = item
  detailDrawer.value = !mobileDetailSheet.value
  await Promise.all([pipelineDetails.loadDetail(), pipelineDetails.loadRuns()])
}

function clearPipeline(): void {
  navigationError.value = ''
  pipelineDetails.clear()
  detailDrawer.value = false
  selectedItem.value = null
}

const pipelineNavigation = usePipelineListNavigation({
  items: pipelines, projectId: toRef(props, 'projectId'),
  ready: computed(() => listLoaded.value && !loading.value && !loadError.value),
  select: item => { void selectPipeline(item) }, clear: clearPipeline,
  invalid: () => { navigationError.value = t('training_core.pipelines.invalidDetailLink') },
})
function openPipeline(item: PipelineListItem): Promise<void> { return pipelineNavigation.open(item) }
function closePipeline(): void { void pipelineNavigation.close() }

async function retryDetail(): Promise<void> { await pipelineDetails.loadDetail() }
async function retryRuns(): Promise<void> { await pipelineDetails.loadRuns() }
function editSelected(): void { if (selectedItem.value) void router.push(`/plugins/training-core/pipelines/${selectedItem.value.pipeline_id}`) }

interface ExperimentOption { id: string; name: string }

const runDialogOpen = ref(false)
const runTarget = ref<PipelineListItem | null>(null)
const runExperimentId = ref('')
const runExperiments = ref<ExperimentOption[]>([])
const runExperimentsLoading = ref(false)
const runExperimentsError = ref('')
const runSubmitting = ref(false)

const runExperimentOptions = computed(() =>
  runExperiments.value.map(item => ({ title: item.name, value: item.id })),
)

/** 严格解析实验列表响应（与 HPO 页面同一契约：{list:[{id,name}]}）。 */
function parseExperimentOptions(value: unknown): ExperimentOption[] {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('实验列表响应不可用')
  const list = (value as { list?: unknown }).list
  if (!Array.isArray(list)) throw new Error('实验列表响应不可用')
  return list.map(item => {
    if (typeof item !== 'object' || item === null || typeof (item as { id?: unknown }).id !== 'string' || typeof (item as { name?: unknown }).name !== 'string') throw new Error('实验列表响应不可用')
    return { id: (item as { id: string }).id, name: (item as { name: string }).name }
  })
}

async function loadRunExperiments(): Promise<void> {
  const serial = ++experimentSerial
  runExperimentsLoading.value = true
  runExperimentsError.value = ''
  try {
    const response = await apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.projects.experiments(props.projectId)), { silent: true })
    if (serial === experimentSerial) runExperiments.value = parseExperimentOptions(response)
  } catch {
    if (serial !== experimentSerial) return
    runExperiments.value = []
    runExperimentsError.value = t('training_core.pipelines.runExperimentsLoadFailed', '实验列表加载失败，请重试')
  } finally {
    if (serial === experimentSerial) runExperimentsLoading.value = false
  }
}

/** 打开触发运行弹窗：步骤任务必须归属实验，先选择再提交。 */
function openRunDialog(item: PipelineListItem): void {
  if (!canRun.value || !item.ready_to_run || actionBusyId.value) return
  runTarget.value = item
  runExperimentId.value = ''
  runExperiments.value = []
  runExperimentsError.value = ''
  runDialogOpen.value = true
  void loadRunExperiments()
}

function closeRunDialog(): void {
  ++experimentSerial
  runDialogOpen.value = false
  runTarget.value = null
}

async function confirmRun(): Promise<void> {
  const item = runTarget.value
  if (!item || !runDialogOpen.value || !canRun.value || !sameUuid(item.project_id, props.projectId)
    || !runExperiments.value.some(option => option.id === runExperimentId.value) || runSubmitting.value || actionBusyId.value) return
  const generation = scope
  runSubmitting.value = true
  actionBusyId.value = `run:${item.pipeline_id}`
  actionError.value = ''
  try {
    const response = await apiCall<unknown>(client => client.post(trainingEndpoints.pipelines.run(item.pipeline_id), { experiment_id: runExperimentId.value }), { silent: true })
    if (generation !== scope) return
    if (response === null) throw new Error('pipeline-run-trigger-failed')
    const trigger = parsePipelineRunTrigger(response)
    if (!sameUuid(trigger.pipeline_id, item.pipeline_id)) throw new Error('pipeline-run-mismatch')
    closeRunDialog()
    showSuccess(t('training_core.pipelines.runTriggered', '运行已触发'))
    await load()
    if (selectedItem.value?.pipeline_id === item.pipeline_id) await pipelineDetails.loadRuns()
    if (generation === scope) await router.push(`/plugins/training-core/pipeline-runs/${encodeURIComponent(trigger.run_id)}`)
  } catch {
    if (generation !== scope) return
    actionError.value = t('training_core.pipelines.runFailed', '运行触发失败，请重试')
    showError(actionError.value)
  } finally {
    if (generation === scope) {
      runSubmitting.value = false
      actionBusyId.value = ''
    }
  }
}

async function deletePipeline(item: PipelineListItem): Promise<void> {
  if (!canWrite.value || actionBusyId.value) return
  const generation = scope
  const accepted = await confirm(t('training_core.pipelines.deleteTitle', '删除流水线'), t('training_core.pipelines.confirmDelete', { name: item.name }), 'warning')
  if (!accepted || generation !== scope || !canWrite.value || actionBusyId.value
    || !pipelines.value.some(row => row.pipeline_id === item.pipeline_id && sameUuid(row.project_id, props.projectId))) return
  actionBusyId.value = `delete:${item.pipeline_id}`
  actionError.value = ''
  try {
    const result = await apiCall<{ deleted: boolean; pipeline_id: string }>(client => client.post(trainingEndpoints.pipelines.delete(item.pipeline_id), {}), { silent: true })
    if (generation !== scope) return
    if (!result?.deleted || !sameUuid(result.pipeline_id, item.pipeline_id)) throw new Error('pipeline-delete-failed')
    showSuccess(t('training_core.pipelines.deleteSuccess', '流水线已删除'))
    if (selectedItem.value?.pipeline_id === item.pipeline_id) closePipeline()
    await load()
  } catch {
    if (generation !== scope) return
    actionError.value = t('training_core.pipelines.deleteFailed', '流水线删除失败，请重试')
    showError(actionError.value)
  } finally {
    if (generation === scope) actionBusyId.value = ''
  }
}

function openCreate(): void { form.value = createInitialForm(); formErrors.value = {}; createError.value = ''; showCreate.value = true }

async function createPipeline(): Promise<void> {
  if (!canCreate.value || creating.value) return
  const generation = scope
  creating.value = true
  formErrors.value = {}
  createError.value = ''
  try {
    const result = await apiCall<{ pipeline_id: string }>(client => client.post(trainingEndpoints.pipelines.create(props.projectId), {
      name: form.value.name.trim(),
      description: form.value.description.trim(),
      steps: form.value.steps.map(step => ({ step_key: step.step_key.trim(), name: step.name.trim(), retry_limit: step.retry_limit, order_index: step.order_index })),
      edges: form.value.edges.map(edge => ({ from_step_key: edge.from_step_key.trim(), to_step_key: edge.to_step_key.trim() })),
    }), { silent: true })
    if (generation !== scope) return
    if (!result?.pipeline_id) throw new Error('pipeline-create-failed')
    showCreate.value = false
    showSuccess(t('training_core.pipelines.createSuccess', '流水线已创建'))
    await load()
  } catch {
    if (generation !== scope) return
    createError.value = t('training_core.pipelines.createFailed', '流水线创建失败，请检查字段后重试')
  } finally {
    if (generation === scope) creating.value = false
  }
}

function addStep(): void {
  const index = form.value.steps.length
  form.value.steps.push({ key: nextFormKey.value++, step_key: `step_${index + 1}`, name: t('training_core.pipelines.defaultStepName', '训练'), retry_limit: 0, order_index: index })
}
function removeStep(index: number): void { if (form.value.steps.length > 1) form.value.steps.splice(index, 1) }
function addEdge(): void { form.value.edges.push({ key: nextFormKey.value++, from_step_key: '', to_step_key: '' }) }
function removeEdge(index: number): void { form.value.edges.splice(index, 1) }

function pipelineState(item: PipelineListItem): string {
  if (item.latest_run_state === 'running') return 'running'
  if (!item.is_valid) return 'invalid'
  return item.ready_to_run ? 'valid' : 'pending_config'
}
function stateColor(state: string): string {
  if (state === 'running') return 'info'
  if (state === 'valid' || state === 'completed') return 'success'
  if (state === 'invalid' || state === 'failed' || state === 'cancelled') return 'error'
  if (state === 'pending_config') return 'warning'
  return 'default'
}
function stateLabel(state: string): string {
  if (state === 'valid') return t('training_core.pipelines.valid', '有效')
  if (state === 'invalid') return t('training_core.pipelines.invalid', '无效')
  if (state === 'pending_config') return t('training_core.pipelines.pendingConfig', '待配置')
  return runStateLabel(state)
}
function triggerLabel(value: string): string { return value === 'manual' ? t('training_core.pipelines.manual', '手动') : t('training_core.pipelines.none', '—') }
function runStateLabel(state: string | null): string { return state ? t(`training_core.pipelines.states.${state}`, t('training_core.pipelines.states.unknown', '未知状态')) : t('training_core.pipelines.none', '—') }
function runColor(state: string | null): string { return state ? stateColor(state) : 'default' }
function runIcon(state: string | null): string {
  if (state === 'completed') return 'mdi-check-circle'
  if (state === 'failed' || state === 'cancelled') return 'mdi-close-circle'
  if (state === 'running') return 'mdi-progress-clock'
  return state ? 'mdi-clock-outline' : 'mdi-minus-circle-outline'
}

onMounted(() => {
  updateMobileDetailViewport()
  mobileMediaQuery = typeof window !== 'undefined' && typeof window.matchMedia === 'function' ? window.matchMedia('(max-width: 959px)') : null
  mobileMediaQuery?.addEventListener('change', updateMobileDetailViewport)
  void load()
})
watch(() => props.projectId, () => {
  ++scope
  clearPipeline()
  closeRunDialog()
  pipelines.value = []
  actionBusyId.value = actionError.value = ''
  showCreate.value = creating.value = runSubmitting.value = false
  void load()
})
onBeforeUnmount(() => {
  ++scope
  ++listSerial
  ++experimentSerial
  pipelineDetails.clear()
  mobileMediaQuery?.removeEventListener('change', updateMobileDetailViewport)
})
</script>

<style scoped>
.training-pipeline-list { min-width: 0; color: rgb(var(--v-theme-on-background)); }
.training-pipeline-list :deep(.v-btn) { text-transform: none !important; }
.training-pipeline-list__header-actions, .training-pipeline-list__row-actions, .training-pipeline-list__form-heading { display: flex; align-items: center; }
.training-pipeline-list__header { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px 16px; align-items: center; margin-bottom: 16px; }
.training-pipeline-list__header-actions { flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.training-pipeline-list__breadcrumb { margin-bottom: 4px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
.training-pipeline-list h1 { margin: 0; font-size: 18px; font-weight: 700; line-height: 1.35; }
.training-pipeline-list__card { min-width: 0; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity)); border-radius: var(--sm-radius, 8px); background: rgb(var(--v-theme-surface)); }
.training-pipeline-list__table-wrap { min-width: 0; overflow-x: auto; }
.training-pipeline-list__table { min-width: 1180px; }
.training-pipeline-list__mobile-list { display: none; }
.training-pipeline-list__mobile-item { padding: 14px; border-bottom: 1px solid rgba(var(--v-border-color), .12); cursor: pointer; }
.training-pipeline-list__mobile-item:last-child { border-bottom: 0; }
.training-pipeline-list__mobile-item:hover, .training-pipeline-list__mobile-item--selected { background: rgba(var(--v-theme-primary), .045); }
.training-pipeline-list__mobile-heading, .training-pipeline-list__mobile-name, .training-pipeline-list__mobile-meta { display: flex; align-items: center; }
.training-pipeline-list__mobile-heading { justify-content: space-between; gap: 12px; }
.training-pipeline-list__mobile-name { min-width: 0; gap: 9px; }
.training-pipeline-list__mobile-name > div { min-width: 0; }
.training-pipeline-list__mobile-name strong, .training-pipeline-list__mobile-name small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-list__mobile-name strong { color: rgb(var(--v-theme-primary)); font-size: 14px; }
.training-pipeline-list__mobile-name small { margin-top: 4px; color: rgba(var(--v-theme-on-surface), .62); font-size: 11px; }
.training-pipeline-list__mobile-meta { flex-wrap: wrap; gap: 6px 14px; margin: 11px 0 0 29px; color: rgba(var(--v-theme-on-surface), .68); font-size: 12px; }
.training-pipeline-list__row { display: grid; grid-template-columns: minmax(180px, 2.2fr) 52px 76px 52px 82px minmax(112px, 1.2fr) 92px minmax(76px, .85fr) minmax(130px, 1.25fr) 168px; gap: 8px; align-items: center; min-height: 66px; padding: 10px 14px; border-bottom: 1px solid rgba(var(--v-border-color), .12); cursor: pointer; }
.training-pipeline-list__row:last-child { border-bottom: 0; }
.training-pipeline-list__row:not(.training-pipeline-list__row--heading):hover, .training-pipeline-list__row--selected { background: rgba(var(--v-theme-primary), .045); }
.training-pipeline-list__row--selected { box-shadow: inset 3px 0 0 rgb(var(--v-theme-primary)); }
.training-pipeline-list__row--heading { min-height: 42px; color: rgba(var(--v-theme-on-surface), .62); background: rgba(var(--v-theme-on-surface), .025); cursor: default; font-size: 11px; text-align: start; }
.training-pipeline-list__row > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-list__name-cell strong, .training-pipeline-list__name-cell small { display: block; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-list__name-cell strong { color: rgb(var(--v-theme-primary)); font-size: 13px; }
.training-pipeline-list__name-cell small { margin-top: 4px; color: rgba(var(--v-theme-on-surface), .62); font-size: 11px; }
.training-pipeline-list__date { font-size: 11px; }
.training-pipeline-list__result { display: flex; align-items: center; gap: 4px; }
.training-pipeline-list__truncate { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-pipeline-list__row-actions { display: flex; min-width: 140px; justify-content: flex-start; }
.training-pipeline-list__row-actions, .training-pipeline-list__row--heading > span:last-child { position: sticky; right: 0; z-index: 1; align-self: stretch; display: flex; align-items: center; justify-content: flex-start; min-width: 168px; margin-block: -10px; padding: 10px 14px; background: rgb(var(--v-theme-surface)); }
.training-pipeline-list__row--heading > span:last-child { background: color-mix(in srgb, rgb(var(--v-theme-on-surface)) 2.5%, rgb(var(--v-theme-surface))); }
.training-pipeline-list__row:not(.training-pipeline-list__row--heading):hover .training-pipeline-list__row-actions, .training-pipeline-list__row--selected .training-pipeline-list__row-actions { background: color-mix(in srgb, rgb(var(--v-theme-primary)) 4.5%, rgb(var(--v-theme-surface))); }
.training-pipeline-list__mobile-actions { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-top: 10px; padding-top: 4px; border-top: 1px solid rgba(var(--v-border-color), .12); }
.training-pipeline-list__mobile-actions time { min-width: 0; color: rgba(var(--v-theme-on-surface), .62); font-size: 11px; overflow-wrap: anywhere; }
.training-pipeline-list__footer { display: flex; justify-content: flex-start; padding: 11px 16px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
.training-pipeline-list__empty, .training-pipeline-list__loading { display: flex; min-height: 220px; flex-direction: column; align-items: center; justify-content: center; gap: 7px; padding: 24px; color: rgba(var(--v-theme-on-surface), .62); text-align: center; }
.training-pipeline-list__empty strong { color: rgb(var(--v-theme-on-surface)); }
.training-pipeline-list__drawer { background: rgb(var(--v-theme-surface)); }
.training-pipeline-list__create-dialog { background: rgb(var(--v-theme-surface)); }
.training-pipeline-list__form-heading { justify-content: space-between; gap: 10px; margin: 18px 0 10px; }
.training-pipeline-list__form-heading--edges { margin-top: 22px; }
.training-pipeline-list__form-heading h3 { margin: 0; font-size: 15px; }
.training-pipeline-list__form-list { display: grid; gap: 8px; }
.training-pipeline-list__form-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 120px 36px; gap: 8px; align-items: center; }
.training-pipeline-list__form-row--edge { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 36px; }
.training-pipeline-list__form-empty { padding: 10px; border: 1px dashed rgba(var(--v-border-color), .3); border-radius: 7px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; text-align: center; }

@media (max-width: 959px) {
  .training-pipeline-list__table-wrap { display: none; }
  .training-pipeline-list__mobile-list { display: block; }
}

@media (max-width: 599px) {
  .training-pipeline-list__header { gap: 8px; }
  .training-pipeline-list__header-actions .v-btn { padding-inline: 12px; }
  .training-pipeline-list__form-row, .training-pipeline-list__form-row--edge { grid-template-columns: minmax(0, 1fr) 36px; }
  .training-pipeline-list__form-row > :nth-child(2), .training-pipeline-list__form-row > :nth-child(3) { grid-column: 1; }
  .training-pipeline-list__form-row > :last-child { grid-column: 2; grid-row: 1 / span 3; }
}
</style>
