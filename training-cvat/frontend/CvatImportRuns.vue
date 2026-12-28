<script setup lang="ts">
import { computed, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { PluginStateView } from '@tenon/plugin-ui'
import {
  cvatImportStatusMeta,
  cvatSourceLabel,
  cvatTemplateLabel,
} from './composables/cvatImportPresentation.ts'
import { cvatEndpoints } from './composables/cvatEndpoints.ts'
import { useCvatPolling } from './composables/useCvatPolling.ts'
import { useCvatImportRuns } from './composables/useCvatImportRuns.ts'
import { CVAT_IMPORT_STATUSES, cvatRunId, useCvatImportNavigation } from './composables/useCvatImportNavigation.ts'
import type { CvatImportRunSummary } from './cvatImportTypes.ts'
import CvatImportRunTable from './components/CvatImportRunTable.vue'
import { useCvatApi } from './composables/useCvatApi.ts'
import { useCvatI18n } from './composables/useCvatI18n.ts'
import CvatImportRunSummaryPanel from './components/CvatImportRunSummaryPanel.vue'

const props = defineProps<{ projectId: string; embedded?: boolean; submittedRunId?: string; cardsOnly?: boolean }>()
const emit = defineEmits<{ completed: []; activity: [active: boolean]; importCards: [cards: Record<string, unknown>[], projectId: string] }>()
const { hasPermission, apiCall } = useCvatApi()
const { t } = useCvatI18n()
const { width } = useDisplay()

const projectId = computed(() => props.projectId)
const { runs, selectedRun, detailOpen, loaded, loadError, busy, load, openRun: selectRun, closeRun: clearRun } = useCvatImportRuns(projectId)
const navigation = useCvatImportNavigation()
const activeRuns = computed(() => runs.value.filter(run => !cvatImportStatusMeta(run.status, t).terminal))
const tracked = new Set<string>()
const completedCards = new Set<string>()
const actionBusy = new Set<string>()
// The server returns latest first. Keep the latest unresolved failure visible even
// when a different import is active, but don't show a failed predecessor of a retry.
const latestFailure = computed(() => runs.value.find((run, index) => run.status === 'failed'
  && !runs.value.slice(0, index).some(newer =>
    newer.dataset_name === run.dataset_name && newer.requested_version === run.requested_version)))
const visibleRuns = computed(() => runs.value.filter(run =>
  run.id === latestFailure.value?.id ||
  !cvatImportStatusMeta(run.status, t).terminal ||
  (tracked.has(cvatRunId(run.id)) && run.status === 'cancelled'),
))
function runDetailUrl(run: CvatImportRunSummary): string {
  return `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports/${encodeURIComponent(run.id)}`
}
async function runAction(run: CvatImportRunSummary, action: 'retry' | 'cancel' | 'dismiss') {
  const pid = projectId.value
  if (actionBusy.has(run.id)) return
  actionBusy.add(run.id)
  try {
    const endpoint = action === 'retry' ? cvatEndpoints.retryImport : action === 'cancel' ? cvatEndpoints.cancelImport : cvatEndpoints.dismissImport
    const response = await apiCall<CvatImportRunSummary>(client => client.post(endpoint(pid, run.id), {}), true)
    if (!response) throw new Error(t('training_cvat.errors.requestFailed', '操作失败，请稍后重试'))
    if (pid === projectId.value) await load()
  } finally { actionBusy.delete(run.id) }
}
if (props.embedded) {
  const polling = useCvatPolling(load)
  watch(projectId, () => {
    polling.reset()
    tracked.clear()
    completedCards.clear()
    const submitted = cvatRunId(props.submittedRunId)
    if (submitted) tracked.add(submitted)
  }, { immediate: true })
  watch(busy, pending => {
    if (pending || !loaded.value) return
    if (!loadError.value) {
      let completed = false
      for (const run of runs.value) {
        const id = cvatRunId(run.id)
        if (!cvatImportStatusMeta(run.status, t).terminal) tracked.add(id)
        else if (run.status === 'completed' && tracked.delete(id)) { completed = true; completedCards.add(id) }
      }
      if (props.cardsOnly) {
        emit('importCards', runs.value.filter((run, index) => {
          if (run.dismissed || run.superseded_by_id) return false
          if (!cvatImportStatusMeta(run.status, t).terminal) return true
          if (run.status === 'completed') return completedCards.has(run.id)
          return (run.status === 'failed' || run.status === 'cancelled') && !runs.value.slice(0, index)
            .some(newer => newer.dataset_name === run.dataset_name && newer.requested_version === run.requested_version)
        }).map(run => ({
          id: run.id, name: run.dataset_name, version: run.requested_version, provider: 'CVAT',
          status: run.status === 'completed' ? 'completed' : cvatImportStatusMeta(run.status, t).terminal ? 'failed' : 'active',
          stage: cvatImportStatusMeta(run.card_cancelled ? 'cancelled' : run.status, t).label, progress: run.progress,
          updatedAt: run.updated_at || run.created_at, datasetId: run.dataset_id || run.target_dataset_id, versionId: run.dataset_version_id, targetDatasetId: run.target_dataset_id,
          datasetUrl: run.target_dataset_id ? `/plugins/training-core/datasets/${encodeURIComponent(run.target_dataset_id)}?projectId=${encodeURIComponent(projectId.value)}` : undefined,
          error: run.status === 'failed' ? run.error_summary?.split('; ')[0] : '',
          detailUrl: runDetailUrl(run),
          retry: hasPermission('plugin.training-cvat.import.write') && ['failed', 'cancelled'].includes(run.status) ? () => runAction(run, 'retry') : undefined,
          edit: hasPermission('plugin.training-cvat.import.write') && ['failed', 'cancelled'].includes(run.status) ? { provider: 'cvat', runId: run.id, parameters: { connection_id: run.connection_id || '', source_kind: run.source_kind, source_id: run.source_id, template_id: run.template_id, dataset_name: run.dataset_name, version: run.requested_version }, ...(run.target_dataset_id && run.source_version_id ? { target: { datasetId: run.target_dataset_id, versionId: run.source_version_id, branchId: run.target_branch_id || '', ...(run.bootstrap_main ? { branchName: 'main', bootstrapMain: true } : {}) }, replaceRun: true } : {}) } : undefined,
          cancel: hasPermission('plugin.training-cvat.import.cancel') && (!cvatImportStatusMeta(run.status, t).terminal || run.status === 'failed' && !run.card_cancelled) ? () => runAction(run, 'cancel') : undefined,
          dismiss: hasPermission('plugin.training-cvat.import.write') && (run.status === 'cancelled' || run.card_cancelled) ? () => runAction(run, 'dismiss') : undefined,
        })), projectId.value)
      }
      emit('activity', activeRuns.value.length > 0)
      if (completed) emit('completed')
    }
    polling.schedule(loadError.value || activeRuns.value.length > 0)
  })
}
const canWrite = computed(() => hasPermission('plugin.training-cvat.import.write'))
const search = computed({ get: () => navigation.state.search, set: (value: string | null) => navigation.setSearch(value) })
const statusFilter = computed({ get: () => navigation.state.status, set: navigation.setStatus })
const isNarrowPhone = computed(() => width.value <= 700)
const newImportUrl = computed(() =>
  `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports/new`,
)
const statusValues = CVAT_IMPORT_STATUSES
const statusFilterItems = computed(() => [
  { title: t('training_cvat.runs.filters.allStatuses', '全部状态'), value: '' },
  ...statusValues.map(status => ({ value: status, title: cvatImportStatusMeta(status, t).label })),
])
const filteredRuns = computed(() => {
  const query = (search.value || '').trim().toLowerCase()
  return runs.value.filter(run => {
    if (statusFilter.value && run.status !== statusFilter.value) return false
    if (!query) return true
    return [run.dataset_name, run.source_name_snapshot, run.template_id, run.format_name_snapshot || '',
      cvatTemplateLabel(run.template_id, t), cvatSourceLabel(run.source_kind, run.source_name_snapshot, t)]
      .some(value => value.toLowerCase().includes(query))
  })
})
const metrics = computed(() => statusValues.reduce<Record<string, number>>((result, status) => {
  result[status] = runs.value.filter(run => run.status === status).length
  return result
}, {}))
const metricCards = computed(() => [
  {
    key: 'active',
    label: t('training_cvat.runs.metrics.active', '处理中'),
    count: runs.value.filter(run => ['exporting', 'waiting_cvat', 'importing', 'validating'].includes(run.status)).length,
    color: 'primary',
    icon: 'mdi-progress-clock',
  },
  { key: 'queued', label: t('training_cvat.runs.metrics.queued', '待处理'), count: metrics.value.queued || 0, color: 'secondary', icon: 'mdi-clock-outline' },
  { key: 'completed', label: t('training_cvat.runs.metrics.completed', '已完成'), count: metrics.value.completed || 0, color: 'success', icon: 'mdi-check-circle-outline' },
  { key: 'failed', label: t('training_cvat.runs.metrics.failed', '失败'), count: metrics.value.failed || 0, color: 'error', icon: 'mdi-alert-circle-outline' },
])
watch([runs, loaded, loadError, () => navigation.state.run, () => filteredRuns.value.length, () => navigation.state.page, () => navigation.state.pageSize], () => {
  if (props.embedded || !loaded.value || loadError.value) return
  navigation.reconcile(filteredRuns.value.length, runs.value.map(run => run.id))
  const next = runs.value.find(run => cvatRunId(run.id) === navigation.state.run)
  if (next) selectRun(next)
  else clearRun()
}, { immediate: true })
function openRun(run: CvatImportRunSummary): void {
  if (runs.value.some(item => item.id === run.id)) navigation.open(run.id)
}
function closeRun(): void { navigation.close(); clearRun() }
function onDetailOpen(value: boolean): void { if (!value) closeRun() }

</script>

<template>
  <template v-if="props.embedded">
    <v-card v-if="(!cardsOnly && visibleRuns.length) || loadError || (!cardsOnly && !loaded && submittedRunId)" variant="outlined" class="mb-4 pa-4" data-testid="dataset-import-progress">
      <div class="d-flex align-center justify-space-between">
        <strong>CVAT · {{ t('training_cvat.progress.title', '导入进度') }}</strong>
        <v-btn size="small" variant="text" prepend-icon="mdi-refresh" :loading="busy" @click="load">
          {{ t('training_cvat.common.actions.refreshStatus', '刷新状态') }}
        </v-btn>
      </div>
      <v-alert v-if="loadError" type="warning" density="compact" variant="tonal">
        {{ t('training_cvat.runs.loadError.title', '暂时无法读取导入记录') }}
      </v-alert>
      <v-progress-linear v-if="!loaded" indeterminate color="primary" />
      <div v-for="run in (cardsOnly ? [] : visibleRuns)" :key="run.id" class="mt-3">
        <div class="d-flex align-center flex-wrap ga-2 mb-1">
          <v-btn variant="text" size="small" :to="runDetailUrl(run)">
            {{ run.dataset_name }}
          </v-btn>
          <span class="text-caption">{{ run.requested_version }}</span>
          <span class="ml-auto">{{ cvatImportStatusMeta(run.status, t).label }}</span>
          <strong>{{ run.progress }}%</strong>
        </div>
        <v-alert v-if="run.status === 'failed'" type="error" density="compact" variant="tonal" class="mb-2">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <span class="text-break">{{ run.error_summary?.split('; ')[0] || t('training_cvat.runs.actions.handleFailure', '查看原因并处理') }}</span>
            <v-btn variant="text" size="small" append-icon="mdi-chevron-right" :to="runDetailUrl(run)">
              {{ t('training_cvat.runs.actions.handleFailure', '查看原因并处理') }}
            </v-btn>
          </div>
        </v-alert>
        <v-progress-linear :model-value="run.progress" :color="cvatImportStatusMeta(run.status, t).color" height="6" rounded :aria-label="run.dataset_name" />
      </div>
    </v-card>
  </template>
  <v-container v-else fluid class="cvat-runs pa-0">
    <header class="cvat-page-header mb-6">
      <div>
        <h1 class="text-h4 mb-0">{{ t('training_cvat.runs.title', 'CVAT 导入记录') }}</h1>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn variant="tonal" prepend-icon="mdi-refresh" :loading="busy" @click="load">{{ t('training_cvat.common.actions.refreshStatus', '刷新状态') }}</v-btn>
        <v-btn v-if="canWrite" color="primary" prepend-icon="mdi-database-import" :to="newImportUrl">{{ t('training_cvat.runs.actions.newImport', '新建导入') }}</v-btn>
      </div>
    </header>

    <PluginStateView
      illustration="no-data-imports"
      :class="{ 'sm-panel': loaded && !loadError && !runs.length }"
      :state="!loaded ? 'loading' : loadError && !runs.length ? 'error' : !runs.length ? 'empty' : 'ready'"
      skeleton-variant="table-rows"
      :skeleton-rows="5"
      :columns="6"
      :title="loadError ? t('training_cvat.runs.loadError.title', '暂时无法读取导入记录') : t('training_cvat.runs.empty.title', '还没有导入记录')"
      :description="loadError ? t('training_cvat.runs.loadError.description', '加载失败，请稍后重试') : t('training_cvat.runs.empty.description', '选择 CVAT Project 或 Task 创建训练数据集版本。')"
      :retry-text="t('training_cvat.runs.loadError.retry', '重新加载')"
      @retry="load"
    >
      <template #empty>
        <v-btn v-if="canWrite" color="primary" size="large" prepend-icon="mdi-plus" class="mt-3" :to="newImportUrl">
          {{ t('training_cvat.runs.empty.action', '从 CVAT 导入第一个数据集') }}
        </v-btn>
        <div v-else class="text-body-2 text-medium-emphasis mt-2" role="note">
          {{ t('training_cvat.runs.empty.readOnly', '你可以查看导入记录，但没有新建导入的权限。请联系当前项目管理员。') }}
        </div>
      </template>

      <v-alert v-if="loadError" type="warning" variant="tonal" class="mb-4" role="alert">
        <div class="font-weight-medium">{{ t('training_cvat.runs.loadError.title', '暂时无法读取导入记录') }}</div>
        <div class="text-body-2 mb-3">{{ t('training_cvat.runs.loadError.description', '加载失败，请稍后重试') }}</div>
        <v-btn variant="outlined" color="warning" prepend-icon="mdi-refresh" :loading="busy" @click="load">
          {{ t('training_cvat.runs.loadError.retry', '重新加载') }}
        </v-btn>
      </v-alert>

      <div class="cvat-runs__metrics mb-4">
        <v-card v-for="metric in metricCards" :key="metric.key" variant="outlined" class="cvat-runs__metric-card">
          <v-card-text>
            <div class="d-flex align-center justify-space-between ga-3">
              <span class="text-body-2 text-medium-emphasis">{{ metric.label }}</span>
              <v-icon :icon="metric.icon" :color="metric.color" size="20" />
            </div>
            <div class="text-h5 mt-2">{{ metric.count }}</div>
          </v-card-text>
        </v-card>
      </div>

      <div class="cvat-runs__filters d-flex flex-wrap align-center ga-3 mb-4">
        <v-text-field
          v-model="search"
          class="cvat-runs__search"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          maxlength="200"
          prepend-inner-icon="mdi-magnify"
          :label="t('training_cvat.runs.filters.search', '搜索导入记录')"
          :placeholder="t('training_cvat.runs.filters.searchHint', '数据集、来源或模板')"
        />
        <v-select
          v-model="statusFilter"
          class="cvat-runs__status-filter"
          density="compact"
          variant="outlined"
          hide-details
          :items="statusFilterItems"
          item-title="title"
          item-value="value"
          :label="t('training_cvat.runs.filters.status', '状态')"
        />
      </div>

      <CvatImportRunTable
        :items="filteredRuns"
        :busy="busy"
        :page="navigation.state.page"
        :page-size="navigation.state.pageSize"
        :sort-by="navigation.sortBy.value"
        @update:page="navigation.state.page = $event"
        @update:page-size="navigation.setPageSize"
        @update:sort-by="navigation.setSort"
        @open="openRun"
      />
    </PluginStateView>

    <v-navigation-drawer
      v-if="selectedRun && !isNarrowPhone"
      :model-value="detailOpen"
      @update:model-value="onDetailOpen"
      location="right"
      temporary
      disable-route-watcher
      width="480"
      class="cvat-runs__detail-drawer"
      :aria-label="t('training_cvat.runs.detail.title', '导入记录详情')"
    >
      <CvatImportRunSummaryPanel :run="selectedRun" :project-id="projectId" @close="closeRun" />
    </v-navigation-drawer>

    <v-bottom-sheet v-if="selectedRun && isNarrowPhone" :model-value="detailOpen" @update:model-value="onDetailOpen" :close-on-back="false" location="bottom" class="cvat-runs__detail-sheet sm-bottom-sheet">
      <div class="cvat-runs__detail-sheet-card sm-bottom-sheet__surface">
        <CvatImportRunSummaryPanel :run="selectedRun" :project-id="projectId" compact-mobile @close="closeRun" />
      </div>
    </v-bottom-sheet>
  </v-container>
</template>

<style scoped>
.cvat-runs {
  width: min(100%, var(--sm-page-max-width, 1600px));
  margin-inline: auto;
}

.cvat-runs :deep(.v-btn) {
  min-height: 44px;
}

.cvat-page-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
}

.cvat-empty-card {
  min-height: 300px;
}

.cvat-runs__metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.cvat-runs__metric-card {
  min-width: 0;
  background: rgb(var(--v-theme-surface));
}

.cvat-runs__filters {
  background: transparent;
}

.cvat-runs__search {
  min-width: min(100%, 320px);
  flex: 1 1 320px;
}

.cvat-runs__status-filter {
  min-width: 180px;
  flex: 0 1 220px;
}

.cvat-runs__detail-drawer :deep(.v-navigation-drawer__content) {
  background: rgb(var(--v-theme-surface));
}

.cvat-runs :deep(.v-btn__content) {
  text-transform: none;
}

@media (max-width: 599px) {
  .cvat-page-header {
    flex-direction: column;
  }


  .cvat-runs__metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .cvat-runs__status-filter,
  .cvat-runs__search {
    min-width: 100%;
    flex-basis: 100%;
  }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
