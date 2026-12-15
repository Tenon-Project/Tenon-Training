<script setup lang="ts">
import { computed, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { PluginStateView } from '@tenon/plugin-ui'
import {
  cvatImportStatusMeta,
  cvatSourceLabel,
  cvatTemplateLabel,
} from './composables/cvatImportPresentation.ts'
import { useCvatImportRuns } from './composables/useCvatImportRuns.ts'
import { CVAT_IMPORT_STATUSES, cvatRunId, useCvatImportNavigation } from './composables/useCvatImportNavigation.ts'
import type { CvatImportRunSummary } from './cvatImportTypes.ts'
import CvatImportRunTable from './components/CvatImportRunTable.vue'
import { useCvatApi } from './composables/useCvatApi.ts'
import { useCvatI18n } from './composables/useCvatI18n.ts'
import CvatImportRunSummaryPanel from './components/CvatImportRunSummaryPanel.vue'

const props = defineProps<{ projectId: string }>()
const { hasPermission } = useCvatApi()
const { t } = useCvatI18n()
const { width } = useDisplay()

const projectId = computed(() => props.projectId)
const { runs, selectedRun, detailOpen, loaded, loadError, busy, load, openRun: selectRun, closeRun: clearRun } = useCvatImportRuns(projectId)
const navigation = useCvatImportNavigation()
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
  if (!loaded.value || loadError.value) return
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
  <v-container fluid class="cvat-runs pa-0">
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
