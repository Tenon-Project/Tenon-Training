<template>
  <v-container fluid class="training-run-list pa-0">
    <div class="training-run-list__context text-caption text-medium-emphasis mb-2">
      <v-btn
        v-if="canReadExperiment"
        icon="mdi-arrow-left"
        variant="text"
        size="small"
        :aria-label="t('training_core.runList.actions.back', '返回实验')"
        :title="t('training_core.runList.actions.back', '返回实验')"
        @click="router.push(experimentDetailRoute)"
      />
      <span>{{ t('training_core.runList.context.experiment', '实验') }}</span>
      <span aria-hidden="true">/</span>
      <strong class="text-truncate">{{ experiment?.name || t('training_core.runList.context.currentExperiment', '当前实验') }}</strong>
      <span aria-hidden="true">/</span>
      <span>{{ t('training_core.runList.title', '实验记录') }}</span>
    </div>

    <header class="training-run-list__header mb-4">
      <div class="training-run-list__title-block">
        <h1 class="text-h4 mb-1">{{ t('training_core.runList.title', '实验记录') }}</h1>
      </div>
      <div class="training-run-list__header-actions" :aria-label="t('training_core.runList.aria.toolbar', '实验记录工具栏')">
        <v-text-field
          v-model.trim="searchQuery"
          class="training-run-list__search"
          variant="outlined"
          density="compact"
          prepend-inner-icon="mdi-magnify"
          hide-details
          clearable
          maxlength="200"
          :label="t('training_core.runList.toolbar.search', '搜索记录名称或标签')"
          :placeholder="t('training_core.runList.toolbar.searchPlaceholder', '例如 baseline 或 lr=0.001')"
        />
        <TrainingRunFilters
          :status="filter.status"
          :framework="filter.framework"
          :status-options="statusOptions"
          :framework-options="frameworkOptions"
          :has-active-filters="hasActiveFilters"
          @update:status="updateFilter('status', $event)"
          @update:framework="updateFilter('framework', $event)"
          @reset="resetFilters"
        />
        <div class="training-run-list__comparison-controls">
          <v-switch
            v-model="comparisonEnabled"
            class="training-run-list__compare-switch"
            color="primary"
            density="compact"
            hide-details
            :label="t('training_core.runList.toolbar.compareMode', '对比模式')"
          />
          <v-chip v-if="selectedRunIds.length" color="primary" variant="tonal" size="small">
            {{ t('training_core.runList.selection.selected', '已选 {count}', { count: selectedRunIds.length }) }}
          </v-chip>
        </div>
        <v-btn
          variant="text"
          icon="mdi-refresh"
          size="small"
          :loading="loading"
          :aria-label="t('training_core.runList.actions.refresh', '刷新')"
          :title="t('training_core.runList.actions.refresh', '刷新')"
          @click="load"
        />
      </div>
    </header>

    <v-alert v-if="selectionError" type="warning" variant="tonal" density="compact" class="mb-4">
      {{ selectionError }}
    </v-alert>

    <div v-if="loadError" class="training-run-list__error">
      <v-alert type="error" variant="tonal">
        <span>{{ loadError }}</span>
        <template #append>
          <v-btn variant="text" size="small" :loading="loading" @click="load">
            {{ t('training_core.common.actions.retry', '重试') }}
          </v-btn>
        </template>
      </v-alert>
    </div>
    <div v-else-if="loading && !items.length" class="training-run-list__loading">
      <v-progress-linear indeterminate color="primary" class="mb-4" />
      <span class="text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>
    <div v-else-if="!serverTotal" class="training-run-list__empty sm-list-table--page">
      <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-experiments'" />
      <h2 class="text-subtitle-1 mt-3 mb-1">{{ hasActiveFilters ? t('training_core.runList.emptyFiltered', '没有符合当前筛选条件的记录') : t('training_core.runList.empty', '暂无实验记录') }}</h2>
      <p class="text-body-2 text-medium-emphasis mb-0">
        {{ hasActiveFilters ? t('training_core.runList.emptyFilteredHint', '可以清除筛选后重新查看本实验的运行记录。') : t('training_core.runList.emptyHint', '运行记录会在 SDK 或 Runner 写入后显示在这里。') }}
      </p>
    </div>
    <div v-else class="training-run-list__workspace">
      <section class="training-run-list__runs-card" :class="comparisonEnabled && selectedRunIds.length >= 2 ? 'training-run-list__runs-card--comparing' : 'sm-list-table--page-frame'" :aria-label="t('training_core.runList.aria.list', '实验记录列表')">
        <div class="training-run-list__runs-card-header">
          <strong>{{ t('training_core.runList.listCount', '共 {count} 条记录', { count: serverTotal }) }}</strong>
          <div class="training-run-list__list-actions">
            <span class="text-caption text-medium-emphasis">{{ pageFrom }}-{{ pageTo }} / {{ serverTotal }}</span>
          </div>
        </div>

        <div class="training-run-list__table-wrap sm-page-table__body" tabindex="0" :aria-label="t('training_core.runList.aria.list')">
          <table class="training-run-list__table sm-list-table">
            <thead>
              <tr>
                <th class="training-run-list__select-col">
                  <input
                    type="checkbox"
                    :checked="allVisibleSelected"
                    :aria-label="t('training_core.runList.selection.selectAll', '选择当前列表中的记录')"
                    @click.stop="toggleAllVisible"
                  />
                </th>
                <th>{{ t('training_core.runList.headers.name', '记录名称') }}</th>
                <th>{{ t('training_core.runList.headers.status', '状态') }}</th>
                <th>{{ t('training_core.runList.context.experiment', '实验') }}</th>
                <th>{{ t('training_core.runList.headers.datasetVersion', '数据集版本') }}</th>
                <th>{{ t('training_core.runList.headers.environmentVersion', '环境版本') }}</th>
                <th>{{ t('training_core.runList.headers.tags', '标签') }}</th>
                <th>{{ t('training_core.runList.headers.startedAt', '开始时间') }}</th>
                <th>{{ t('training_core.runList.headers.duration', '时长') }}</th>
                <th>{{ t('training_core.runList.headers.latestMetric', '最新指标') }}</th>
                <th class="training-run-list__action-col">{{ t('training_core.runList.headers.actions', '操作') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in pagedItems" :key="item.id" @click="openRun(item.id)">
                <td class="training-run-list__select-col" @click.stop>
                  <input
                    type="checkbox"
                    :checked="selectedRunIds.includes(item.id)"
                    :aria-label="t('training_core.runList.selection.selectRun', '选择 {name}', { name: runDisplayName(item) })"
                    @change="toggleSelection(item.id)"
                  />
                </td>
                <td class="training-run-list__name-cell">
                  <span class="text-primary" :title="runDisplayName(item)">{{ runDisplayName(item) }}</span>
                </td>
                <td>
                  <v-chip size="x-small" :color="statusColor(item.status)" variant="tonal" class="training-run-list__status-chip">
                    {{ statusLabel(item.status) }}
                  </v-chip>
                </td>
                <td class="training-run-list__lineage-cell" :title="experimentLabel(item)">
                  <span>{{ experimentLabel(item) }}</span>
                </td>
                <td class="training-run-list__lineage-cell" :title="datasetLabel(item)">
                  <span>{{ datasetLabel(item) }}</span>
                </td>
                <td class="training-run-list__lineage-cell" :title="environmentLabel(item)">
                  <span>{{ environmentLabel(item) }}</span>
                </td>
                <td>
                  <div class="training-run-list__tags">
                    <v-chip v-for="(value, key) in visibleTags(item.tags)" :key="String(key)" size="x-small" variant="tonal">
                      {{ key }}={{ value }}
                    </v-chip>
                    <span v-if="!Object.keys(visibleTags(item.tags)).length" class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span>
                  </div>
                </td>
                <td class="training-run-list__time-cell">{{ formatTime(item.started_at || item.created_at) || t('training_core.common.empty', '-') }}</td>
                <td class="training-run-list__duration-cell">{{ formatDuration(item) }}</td>
                <td class="training-run-list__metric-cell">
                  <template v-if="item.presentation?.latest_metric">
                    <span class="training-run-list__metric-name">{{ item.presentation.latest_metric.name }}</span>
                    <span class="text-success">{{ item.presentation.latest_metric.value }}</span>
                  </template>
                  <span v-else class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span>
                </td>
                <td class="training-run-list__action-col">
                  <div class="sm-row-actions">
                  <v-btn icon="mdi-open-in-new" variant="text" size="small" :aria-label="t('training_core.runList.actions.open', '打开记录详情')" :title="t('training_core.runList.actions.open', '打开记录详情')" @click.stop="openRun(item.id)" />
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="training-run-list__mobile-list sm-page-table__body">
          <article v-for="item in pagedItems" :key="item.id" class="training-run-list__mobile-item" @click="openRunFromMobile(item)">
            <div class="training-run-list__mobile-top">
              <input
                type="checkbox"
                :checked="selectedRunIds.includes(item.id)"
                :aria-label="t('training_core.runList.selection.selectRun', '选择 {name}', { name: runDisplayName(item) })"
                @click.stop
                @change.stop="toggleSelection(item.id)"
              />
              <span class="text-primary text-truncate" :title="runDisplayName(item)">{{ runDisplayName(item) }}</span>
              <v-chip size="small" :color="statusColor(item.status)" variant="tonal">{{ statusLabel(item.status) }}</v-chip>
            </div>
            <div class="training-run-list__mobile-context text-caption text-medium-emphasis">
              {{ experimentLabel(item) }} · {{ sourceLabel(item.source) }}
            </div>
            <div v-if="item.presentation?.datasets.length || item.presentation?.environment" class="training-run-list__mobile-resources text-caption text-medium-emphasis">
              <span v-if="item.presentation?.datasets.length">{{ datasetLabel(item) }}</span>
              <span v-if="item.presentation?.environment">{{ environmentLabel(item) }}</span>
            </div>
            <div class="training-run-list__mobile-meta">
              <span v-if="item.presentation?.latest_metric">{{ latestMetricLabel(item) }}</span>
              <span>{{ formatDuration(item) }}</span>
              <span>{{ formatTime(item.started_at || item.created_at) || t('training_core.common.empty', '-') }}</span>
            </div>
            <div class="training-run-list__mobile-tags">
              <v-chip v-for="(value, key) in visibleTags(item.tags)" :key="String(key)" size="x-small" variant="tonal">
                {{ key }}={{ value }}
              </v-chip>
              <span v-if="!Object.keys(visibleTags(item.tags)).length" class="text-caption text-medium-emphasis">{{ sourceLabel(item.source) }}</span>
            </div>
          </article>
        </div>

        <footer class="training-run-list__pagination text-caption text-medium-emphasis">
          <span>
            {{ t('training_core.runList.pagination.showing', '显示 {from}-{to} / {total} 条', { from: pageFrom, to: pageTo, total: serverTotal }) }}
          </span>
          <div class="training-run-list__pagination-controls">
            <v-select
              v-model="pageSize"
              class="training-run-list__page-size"
              :items="pageSizeOptions"
              density="compact"
              variant="outlined"
              hide-details
              :label="t('training_core.runList.pagination.pageSize', '每页')"
            />
            <v-pagination
              v-model="page"
              class="training-run-list__pager"
              :length="maxPage"
              :total-visible="5"
              density="compact"
              variant="text"
              :aria-label="t('training_core.runList.pagination.aria', 'Run 列表分页')"
            />
          </div>
        </footer>
      </section>

      <section v-if="comparisonEnabled && selectedRunIds.length >= 2" class="training-run-list__comparison-card">
        <RunComparisonPanel
          :result="comparisonResult"
          :selected-runs="selectedRuns"
          :loading="comparisonLoading"
          :error="comparisonError"
          @clear="clearSelection"
          @open-run="openRun"
        />
      </section>
    </div>

    <v-navigation-drawer
      v-model="detailDrawerOpen"
      location="right"
      temporary
      disable-route-watcher
      :width="560"
      class="training-run-list__detail-drawer"
      :aria-label="t('training_core.runList.aria.detailDrawer')"
    >
      <TrainingRunDetail
        v-if="drawerRunId"
        :run-id="drawerRunId"
        embedded
        @close="closeDetailDrawer"
      />
    </v-navigation-drawer>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import RunComparisonPanel from './components/RunComparisonPanel.vue'
import TrainingRunFilters, { type RunFilterOption } from './components/TrainingRunFilters.vue'
import TrainingRunDetail from './TrainingRunDetail.vue'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingDetailSelection } from './composables/useTrainingDetailSelection.ts'
import { sameUuid } from './utils/uuid.ts'
import {
  formatDistinctRunDisplayName,
  parseRunComparisonResponse,
  parseTrackingRunSearchPage,
  type RunComparisonResponse,
  type TrackingRunListItem,
} from './utils/runTracking.ts'

interface ExperimentResponse {
  id: string
  project_id: string
  name?: string
}

const props = defineProps<{ experimentId: string }>()
const router = useRouter()
const route = useRoute()
const { apiCall, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const items = ref<TrackingRunListItem[]>([])
const detailSelection = useTrainingDetailSelection('runId', computed(() => items.value.map(item => item.id)))
const drawerRunId = detailSelection.selectedId
const detailDrawerOpen = computed({
  get: () => Boolean(drawerRunId.value),
  set: (open: boolean) => { if (!open) void detailSelection.close() },
})
const serverTotal = ref(0)
const selectedRunItems = ref<Record<string, TrackingRunListItem>>({})
const projectId = ref('')
const experiment = ref<ExperimentResponse | null>(null)
const loadError = ref('')
const searchQuery = computed({
  get: () => queryText('q').slice(0, 200),
  set: (value: string | null) => updateListQuery({ q: value?.trim() || undefined, page: undefined }, true),
})
const filter = computed(() => ({
  status: statusOptions.value.some(item => item.value === queryText('status')) ? queryText('status') : null,
  framework: frameworkOptions.value.some(item => item.value === queryText('framework')) ? queryText('framework') : null,
}))
const comparisonEnabled = ref(true)
const selectedRunIds = ref<string[]>([])
const comparisonLoading = ref(false)
const comparisonError = ref('')
const comparisonResult = ref<RunComparisonResponse | null>(null)
const selectionError = ref('')
const pageSizeOptions = [20, 50, 100]
const page = computed({
  get: () => {
    const value = Number(queryText('page'))
    return Number.isSafeInteger(value) && value > 0 ? value : 1
  },
  set: (value: number) => updateListQuery({ page: value > 1 ? String(value) : undefined }),
})
const pageSize = computed({
  get: () => pageSizeOptions.includes(Number(queryText('pageSize'))) ? Number(queryText('pageSize')) : 20,
  set: (value: number) => updateListQuery({ pageSize: value === 20 ? undefined : String(value), page: undefined }),
})

const experimentDetailRoute = computed(() => `/plugins/training-core/experiments/${props.experimentId}`)
const canReadExperiment = computed(() => hasPermission('plugin.training-core.experiment.read'))

const statusOptions = computed<RunFilterOption[]>(() => [
  { value: 'running', title: t('training_core.runList.statuses.running', '运行中') },
  { value: 'finished', title: t('training_core.runList.statuses.finished', '已完成') },
  { value: 'failed', title: t('training_core.runList.statuses.failed', '失败') },
  { value: 'cancelled', title: t('training_core.runList.statuses.cancelled', '已取消') },
  { value: 'killed', title: t('training_core.runList.statuses.killed', '已终止') },
])

const frameworkOptions = computed<RunFilterOption[]>(() => [
  { value: 'pytorch', title: t('training_core.runList.frameworks.pytorch', 'PyTorch') },
  { value: 'tensorflow', title: t('training_core.runList.frameworks.tensorflow', 'TensorFlow') },
  { value: 'sklearn', title: t('training_core.runList.frameworks.sklearn', 'scikit-learn') },
  { value: 'hf_trainer', title: t('training_core.runList.frameworks.hfTrainer', 'Hugging Face Trainer') },
  { value: 'lightning', title: t('training_core.runList.frameworks.lightning', 'PyTorch Lightning') },
  { value: 'rllib', title: t('training_core.runList.frameworks.rllib', 'Ray RLlib') },
  { value: 'yolo', title: t('training_core.runList.frameworks.yolo', 'YOLO') },
])

const hasActiveFilters = computed(() => Boolean((searchQuery.value ?? '').trim() || filter.value.status || filter.value.framework))
const maxPage = computed(() => Math.max(1, Math.ceil(serverTotal.value / pageSize.value)))
const pagedItems = computed(() => items.value)
const pageFrom = computed(() => serverTotal.value ? Math.min((page.value - 1) * pageSize.value + 1, serverTotal.value) : 0)
const pageTo = computed(() => Math.min(page.value * pageSize.value, serverTotal.value))
const selectedRuns = computed(() => selectedRunIds.value
  .map(id => selectedRunItems.value[id])
  .filter((item): item is TrackingRunListItem => Boolean(item)))
const allVisibleSelected = computed(() => pagedItems.value.length > 0 && pagedItems.value.every(item => selectedRunIds.value.includes(item.id)))
async function resolveExperiment(experimentId: string): Promise<ExperimentResponse> {
  if (experiment.value && sameUuid(experiment.value.id, experimentId)) return experiment.value
  const response = await apiCall<unknown>(c => c.get<ExperimentResponse>(trainingEndpoints.tracking.experimentContext(experimentId)), { silent: true })
  if (!isRecord(response) || typeof response.id !== 'string' || !sameUuid(response.id, experimentId)
    || typeof response.project_id !== 'string' || !response.project_id) {
    throw new Error('Training experiment response unavailable')
  }
  return {
    id: response.id,
    project_id: response.project_id,
    name: typeof response.name === 'string' ? response.name : undefined,
  }
}

function buildSearchQuery(): string {
  const clauses: string[] = []
  if (filter.value.status) clauses.push(`status = ${JSON.stringify(filter.value.status)}`)
  if (filter.value.framework) clauses.push(`framework = ${JSON.stringify(filter.value.framework)}`)
  return clauses.join(' and ')
}

let loadRequestSerial = 0

async function load(): Promise<void> {
  const requestSerial = ++loadRequestSerial
  const targetExperimentId = props.experimentId
  loading.value = true
  loadError.value = ''
  try {
    const scope = await resolveExperiment(targetExperimentId)
    if (requestSerial !== loadRequestSerial || props.experimentId !== targetExperimentId) return
    projectId.value = scope.project_id
    experiment.value = scope
    const response = await apiCall<unknown>(
      c => c.get(trainingEndpoints.runSearch.search(scope.project_id, {
        experiment_id: scope.id,
        query: buildSearchQuery(),
        text: (searchQuery.value ?? '').trim(),
        limit: pageSize.value,
        offset: (page.value - 1) * pageSize.value,
        sort_by: 'created_at',
        sort_desc: true,
      })),
      { silent: true },
    )
    if (requestSerial !== loadRequestSerial || props.experimentId !== targetExperimentId) return
    const parsed = parseTrackingRunSearchPage(response)
    if (parsed.items.some(item => !sameUuid(item.project_id, scope.project_id) || !sameUuid(item.experiment_id, scope.id))) {
      throw new Error('Training run search scope unavailable')
    }
    items.value = parsed.items
    serverTotal.value = parsed.total
    for (const item of parsed.items) selectedRunItems.value[item.id] = item
    if (selectedRunIds.value.length < 2) comparisonResult.value = null
  } catch {
    if (requestSerial !== loadRequestSerial || props.experimentId !== targetExperimentId) return
    items.value = []
    serverTotal.value = 0
    comparisonResult.value = null
    loadError.value = t('training_core.runList.errors.loadFailed', '无法加载实验记录，请稍后重试')
  } finally {
    if (requestSerial === loadRequestSerial && props.experimentId === targetExperimentId) loading.value = false
  }
}

let comparisonRequestSerial = 0

async function compareSelected(): Promise<void> {
  const requestSerial = ++comparisonRequestSerial
  if (!comparisonEnabled.value || selectedRunIds.value.length < 2 || !projectId.value) {
    comparisonResult.value = null
    comparisonError.value = ''
    comparisonLoading.value = false
    return
  }
  comparisonLoading.value = true
  comparisonError.value = ''
  const targetProjectId = projectId.value
  const runIds = [...selectedRunIds.value]
  try {
    const response = await apiCall<unknown>(
      c => c.post(trainingEndpoints.runSearch.compare(targetProjectId), {
        run_ids: runIds,
        max_points: 160,
      }),
      { silent: true },
    )
    if (requestSerial !== comparisonRequestSerial) return
    const parsed = parseRunComparisonResponse(response)
    if (parsed.runs.length !== runIds.length || !runIds.every(id => parsed.runs.some(run => sameUuid(run.id, id)))) {
      throw new Error('Training comparison scope unavailable')
    }
    comparisonResult.value = parsed
  } catch {
    if (requestSerial !== comparisonRequestSerial) return
    comparisonResult.value = null
    comparisonError.value = t('training_core.runList.comparison.loadFailed', '无法加载实验记录对比，请重试')
  } finally {
    if (requestSerial === comparisonRequestSerial) comparisonLoading.value = false
  }
}

function toggleSelection(runId: string): void {
  selectionError.value = ''
  if (selectedRunIds.value.includes(runId)) {
    selectedRunIds.value = selectedRunIds.value.filter(id => id !== runId)
    return
  }
  if (selectedRunIds.value.length >= 12) {
    selectionError.value = t('training_core.runList.selection.limit', '最多同时选择 12 条记录')
    return
  }
  selectedRunIds.value = [...selectedRunIds.value, runId]
}

function toggleAllVisible(): void {
  selectionError.value = ''
  if (allVisibleSelected.value) {
    const visibleIds = new Set(pagedItems.value.map(item => item.id))
    selectedRunIds.value = selectedRunIds.value.filter(id => !visibleIds.has(id))
    return
  }
  const next = [...selectedRunIds.value]
  for (const item of pagedItems.value) {
    if (next.includes(item.id)) continue
    if (next.length >= 12) {
      selectionError.value = t('training_core.runList.selection.limit', '最多同时选择 12 条记录')
      break
    }
    next.push(item.id)
  }
  selectedRunIds.value = next
}

function clearSelection(): void {
  comparisonRequestSerial += 1
  selectedRunIds.value = []
  selectedRunItems.value = {}
  comparisonResult.value = null
  comparisonError.value = ''
  comparisonLoading.value = false
  selectionError.value = ''
}

function resetFilters(): void {
  updateListQuery({ q: undefined, status: undefined, framework: undefined, page: undefined })
}

function queryText(key: string): string {
  const value = route.query[key]
  return typeof value === 'string' ? value : ''
}

function updateListQuery(patch: Record<string, string | undefined>, replace = false): void {
  const query = { ...route.query, ...patch }
  delete query.runId
  for (const key of Object.keys(patch)) if (query[key] === undefined) delete query[key]
  const target = { query, hash: route.hash }
  void (replace ? router.replace(target) : router.push(target))
}

function updateFilter(key: 'status' | 'framework', value: string | null): void {
  updateListQuery({ [key]: value || undefined, page: undefined })
}

function openRun(runId: string): void {
  void detailSelection.select(runId)
}

function openRunFromMobile(item: TrackingRunListItem): void {
  const query = { ...route.query }
  delete query.runId
  void router.push({ path: `/plugins/training-core/runs/${item.id}`, query, hash: route.hash })
}

function closeDetailDrawer(): void {
  void detailSelection.close()
}

function runDisplayName(item: TrackingRunListItem): string {
  return formatDistinctRunDisplayName(item, items.value, t('training_core.runList.unnamed', '未命名 Run'))
}

function experimentLabel(item: TrackingRunListItem): string {
  return item.presentation?.experiment_name || t('training_core.common.empty', '-')
}

function datasetLabel(item: TrackingRunListItem): string {
  const datasets = item.presentation?.datasets ?? []
  if (!datasets.length) return t('training_core.common.empty', '-')
  const first = datasets[0]
  const label = t('training_core.runList.lineage.datasetVersion', '{name} · {version}', first)
  return datasets.length > 1
    ? t('training_core.runList.lineage.additionalDatasets', '{label} +{count}', { label, count: datasets.length - 1 })
    : label
}

function environmentLabel(item: TrackingRunListItem): string {
  const environment = item.presentation?.environment
  return environment
    ? t('training_core.runList.lineage.environmentVersion', '{name} v{version}', environment)
    : t('training_core.common.empty', '-')
}

function latestMetricLabel(item: TrackingRunListItem): string {
  const metric = item.presentation?.latest_metric
  return metric
    ? t('training_core.runList.lineage.latestMetric', '{name}: {value}', metric)
    : t('training_core.common.empty', '-')
}

function statusColor(status: string): string {
  if (status === 'finished') return 'success'
  if (status === 'running') return 'info'
  if (status === 'failed' || status === 'killed') return 'error'
  if (status === 'cancelled') return 'warning'
  return 'default'
}

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    running: '运行中', finished: '已完成', failed: '失败', cancelled: '已取消', killed: '已终止',
  }
  return labels[status]
    ? t(`training_core.runList.statuses.${status}`, labels[status])
    : t('training_core.runList.statuses.unknown', '未知状态')
}

function sourceLabel(source: string): string {
  const labels: Record<string, string> = {
    sdk: 'SDK', runner: 'Runner', manual: '手动记录', framework: '框架',
    framework_epoch: '框架 Epoch', framework_eval: '框架评估', framework_final: '框架最终结果',
    tensorboard: 'TensorBoard', log_parser: '日志解析器',
  }
  return labels[source]
    ? t(`training_core.runDetail.sources.${source}`, labels[source])
    : t('training_core.runDetail.sources.unknown', '受控来源')
}

function visibleTags(tags: Record<string, string>): Record<string, string> {
  return Object.fromEntries(Object.entries(tags).slice(0, 3))
}

function formatTime(value?: string | null): string {
  if (!value) return ''
  try {
    return new Date(value).toLocaleString(undefined, {
      year: 'numeric', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
    })
  } catch { return value }
}

function formatDuration(item: TrackingRunListItem): string {
  if (!item.started_at || !item.ended_at) return t('training_core.common.empty', '-')
  const seconds = Math.max(0, Math.round((new Date(item.ended_at).getTime() - new Date(item.started_at).getTime()) / 1000))
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const remainder = seconds % 60
  if (hours) return t('training_core.runList.duration.hms', '{hours}h {minutes}m', { hours, minutes })
  return t('training_core.runList.duration.ms', '{minutes}m {seconds}s', { minutes, seconds: remainder })
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

watch([selectedRunIds, comparisonEnabled], () => { void compareSelected() }, { deep: true })
watch([searchQuery, () => filter.value.status, () => filter.value.framework, page, pageSize], () => {
  void load()
})
watch(serverTotal, () => {
  if (page.value > maxPage.value) page.value = maxPage.value
})
watch(() => props.experimentId, () => {
  projectId.value = ''
  experiment.value = null
  items.value = []
  serverTotal.value = 0
  loading.value = true
  clearSelection()
  if (page.value !== 1) page.value = 1
  else void load()
}, { flush: 'sync' })

onMounted(() => { void load() })
</script>

<style scoped>
.training-run-list {
  container-type: inline-size;
  min-width: 0;
  max-width: 100%;
  color: rgb(var(--v-theme-on-background));
}

.training-run-list__context {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 0.5rem;
}

.training-run-list__context .v-btn { margin-left: -0.6rem; }

.training-run-list__header,
.training-run-list__header-actions,
.training-run-list__runs-card-header,
.training-run-list__pagination {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

.training-run-list__header { justify-content: space-between; }
.training-run-list__title-block { min-width: 0; }
.training-run-list__header-actions { justify-content: flex-end; flex-wrap: wrap; }
.training-run-list__search { width: min(100%, 260px); }
.training-run-list__compare-switch { flex: 0 0 auto; }
.training-run-list__comparison-controls { display: flex; align-items: center; gap: 0.5rem; }

.training-run-list__workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  gap: 0.75rem;
}

.training-run-list__runs-card,
.training-run-list__comparison-card,
.training-run-list__empty,
.training-run-list__loading {
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 0.55rem;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-run-list__comparison-card { min-width: 0; overflow: hidden; }
.training-run-list__runs-card--comparing .sm-page-table__body { max-height: min(45vh, 480px); overflow: auto; }
.training-run-list__runs-card-header { justify-content: space-between; padding: 0.85rem 1.1rem; border-bottom: 1px solid rgb(var(--v-theme-outline-variant)); }
.training-run-list__list-actions { display: flex; align-items: center; gap: 0.35rem; }
.training-run-list__table-wrap { overflow-x: auto; }

.training-run-list__table { width: 100%; min-width: 1120px; table-layout: fixed; border-collapse: collapse; font-size: 0.75rem; }
.training-run-list__table th,
.training-run-list__table td { padding: 0.8rem 0.65rem; border-bottom: 1px solid rgb(var(--v-theme-outline-variant)); text-align: left; }
.training-run-list__table td { overflow-wrap: normal; word-break: normal; }
.training-run-list__table thead th { background: rgb(var(--v-theme-surface-variant)); color: rgb(var(--v-theme-on-surface-variant)); font-size: 0.75rem; font-weight: 600; white-space: nowrap; }
.training-run-list__table tbody tr { cursor: pointer; transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1)); }
.training-run-list__table tbody tr:hover { background: rgb(var(--v-theme-surface-variant)); }
.training-run-list__table tbody tr:last-child td { border-bottom: 0; }
.training-run-list__select-col { width: 2.5rem; text-align: center !important; }
.training-run-list__action-col { width: 4.25rem; }
.training-run-list__name-cell { min-width: 0; font-weight: 600; }
.training-run-list__name-cell > span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-run-list__lineage-cell { min-width: 0; color: rgb(var(--v-theme-on-surface-variant)); }
.training-run-list__lineage-cell > span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-run-list__metric-cell { white-space: nowrap; }
.training-run-list__metric-name { display: block; color: rgb(var(--v-theme-on-surface-variant)); font-size: 0.6875rem; }
.training-run-list__table th:nth-child(2),
.training-run-list__table td:nth-child(2) { width: 16%; }
.training-run-list__table th:nth-child(3),
.training-run-list__table td:nth-child(3) { width: 5.5rem; }
.training-run-list__table th:nth-child(4),
.training-run-list__table td:nth-child(4) { width: 9%; }
.training-run-list__table th:nth-child(5),
.training-run-list__table td:nth-child(5) { width: 11%; }
.training-run-list__table th:nth-child(6),
.training-run-list__table td:nth-child(6) { width: 10%; }
.training-run-list__table th:nth-child(7),
.training-run-list__table td:nth-child(7) { width: 11%; }
.training-run-list__table th:nth-child(8),
.training-run-list__table td:nth-child(8) { width: 9%; font-size: 0.72rem; line-height: 1.25; }
.training-run-list__table th:nth-child(9),
.training-run-list__table td:nth-child(9) { width: 7%; }
.training-run-list__table th:nth-child(10),
.training-run-list__table td:nth-child(10) { width: 8%; }
.training-run-list__time-cell { font-size: 0.7rem; line-height: 1.25; }
.training-run-list__duration-cell { white-space: nowrap; }

.training-run-list__tags,
.training-run-list__mobile-tags { display: flex; flex-wrap: wrap; gap: 0.25rem; min-width: 0; }
.training-run-list__tags :deep(.v-chip) { max-width: 100%; overflow: hidden; }
.training-run-list__tags :deep(.v-chip__content) { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-run-list__status-chip { white-space: nowrap; max-width: 100%; }
.training-run-list__pagination { justify-content: space-between; flex-wrap: wrap; padding: 0.8rem 1.1rem; }
.training-run-list__pagination-controls { display: flex; min-width: 0; align-items: center; justify-content: flex-end; gap: 0.55rem; }
.training-run-list__page-size { flex: 0 0 112px; min-width: 0; }
.training-run-list__pager { flex: 0 1 auto; min-width: 0; }
.training-run-list__mobile-list { display: none; }
.training-run-list__mobile-item {
  display: grid;
  gap: 0.55rem;
  padding: 0.85rem 1rem;
  border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}
.training-run-list__mobile-item:hover { background: rgb(var(--v-theme-surface-variant)); }
.training-run-list__mobile-item:last-child { border-bottom: 0; }
.training-run-list__mobile-top,
.training-run-list__mobile-meta { display: grid; min-width: 0; align-items: center; gap: 0.55rem; }
.training-run-list__mobile-top { grid-template-columns: auto minmax(0, 1fr) auto; }
.training-run-list__mobile-top > .text-truncate { min-width: 0; font-weight: 600; }
.training-run-list__mobile-meta { grid-template-columns: minmax(0, 1fr) auto; color: rgb(var(--v-theme-on-surface-variant)); font-size: 0.75rem; }
.training-run-list__mobile-meta span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-run-list__mobile-context,
.training-run-list__mobile-resources { min-width: 0; overflow-wrap: anywhere; }
.training-run-list__mobile-resources { display: flex; flex-wrap: wrap; gap: 0.25rem 0.75rem; }
.training-run-list__mobile-meta span:last-child { grid-column: 1 / -1; }
.training-run-list__mobile-tags :deep(.v-chip) { max-width: 100%; }
.training-run-list__mobile-tags :deep(.v-chip__content) { min-width: 0; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.training-run-list__empty,
.training-run-list__loading { display: flex; min-height: 300px; flex-direction: column; align-items: center; justify-content: center; padding: 2.5rem 1.25rem; text-align: center; }
.training-run-list__error { min-width: 0; }

input[type='checkbox'] { width: 1.1rem; height: 1.1rem; accent-color: rgb(var(--v-theme-primary)); cursor: pointer; }

.training-run-list__detail-drawer {
  max-width: 100vw;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  border-left: 1px solid rgb(var(--v-theme-outline-variant));
}

@container (max-width: 767px) {
  .training-run-list__header { align-items: stretch; flex-direction: column; }
  .training-run-list__header-actions { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.5rem; }
  .training-run-list__search { width: auto; min-width: 0; }
  .training-run-list__comparison-controls { grid-column: 1; grid-row: 2; }
  .training-run-list__header-actions > .v-btn { grid-column: 2; grid-row: 2; }
  .training-run-list__table-wrap { display: none; }
  .training-run-list__mobile-list { display: grid; }
  .training-run-list__pagination { justify-content: center; gap: 0.55rem; }
  .training-run-list__pagination-controls { width: 100%; justify-content: center; }
}

@container (max-width: 420px) {
  .training-run-list__context { font-size: 0.7rem; }
  .training-run-list__pagination { align-items: stretch; }
  .training-run-list__pagination > span { width: 100%; text-align: center; }
  .training-run-list__pagination-controls { flex-wrap: wrap; }
  .training-run-list__pager { max-width: 100%; overflow-x: auto; }
}
</style>
