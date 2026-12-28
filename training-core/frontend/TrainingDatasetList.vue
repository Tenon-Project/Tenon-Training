<template>
  <v-container fluid class="training-datasets" :class="{ 'training-datasets--embedded': props.embedded }">
    <header v-if="!props.embedded" class="training-datasets__header">
      <div class="training-datasets__heading">
        <h1 class="training-datasets__title">{{ t('training_core.datasetList.title', '数据集') }}</h1>
      </div>
      <div class="training-datasets__header-actions">
        <v-btn
          v-if="canWrite"
          variant="tonal"
          size="small"
          rounded="lg"
          prepend-icon="mdi-cloud-download-outline"
          @click="openImport()"
        >
          {{ t('training_core.datasetList.actions.import', '从外部导入') }}
        </v-btn>
        <v-btn
          v-if="canWrite"
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          prepend-icon="mdi-plus"
          @click="openCreate()"
        >
          {{ t('training_core.datasetList.actions.create', '新建数据集') }}
        </v-btn>
      </div>
    </header>

    <div class="training-datasets__toolbar-wrap">
      <div class="training-datasets__toolbar">
        <v-text-field
          v-model="searchQuery"
          density="compact"
          variant="outlined"
          hide-details
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.datasetList.searchPlaceholder', '搜索数据集名称...')"
          class="search"
          clearable
        />
        <v-select
          v-model="sortBy"
          :items="sortItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          prepend-inner-icon="mdi-sort"
          :label="t('training_core.datasetList.sort.label', '排序')"
          class="toolbar-filter toolbar-filter--sort"
        />
        <v-btn
          :variant="filtersOpen || activeExtraFilterCount > 0 ? 'tonal' : 'outlined'"
          :color="activeExtraFilterCount > 0 ? 'primary' : undefined"
          size="small"
          rounded="lg"
          prepend-icon="mdi-filter-variant"
          class="training-datasets__filter-toggle"
          @click="filtersOpen = !filtersOpen"
        >
          {{ t('training_core.datasetList.actions.filters', '筛选') }}
          <span v-if="activeExtraFilterCount > 0" class="training-datasets__filter-count">{{ activeExtraFilterCount }}</span>
        </v-btn>

        <div class="training-datasets__toolbar-right">
          <v-btn-toggle
            v-model="viewMode"
            mandatory
            density="compact"
            variant="outlined"
            divided
            rounded="lg"
            color="primary"
            class="d-none d-md-inline-flex training-datasets__view-toggle"
          >
            <v-btn
              value="cards"
              size="small"
              rounded="0"
              icon="mdi-view-grid-outline"
              :aria-label="t('training_core.datasetList.viewModes.cards', 'Hub 卡片')"
              :title="t('training_core.datasetList.viewModes.cards', 'Hub 卡片')"
            />
            <v-btn
              value="table"
              size="small"
              rounded="0"
              icon="mdi-table"
              :aria-label="t('training_core.datasetList.viewModes.table', '列表视图')"
              :title="t('training_core.datasetList.viewModes.table', '列表视图')"
            />
          </v-btn-toggle>
          <v-btn
            class="training-datasets__refresh-btn"
            icon="mdi-refresh"
            color="default"
            size="small"
            variant="text"
            rounded="lg"
            :loading="loading"
            :aria-label="t('training_core.datasetList.actions.refresh', '刷新')"
            :title="t('training_core.datasetList.actions.refresh', '刷新')"
            @click="load"
          />
          <v-btn
            v-if="props.embedded && canWrite"
            variant="tonal"
            size="small"
            rounded="lg"
            prepend-icon="mdi-cloud-download-outline"
            @click="openImport()"
          >
            {{ t('training_core.datasetList.actions.import', '从外部导入') }}
          </v-btn>
          <v-btn
            v-if="props.embedded && canWrite"
            color="primary"
            variant="flat"
            size="small"
            rounded="lg"
            prepend-icon="mdi-plus"
            @click="openCreate()"
          >
            {{ t('training_core.datasetList.actions.create', '新建数据集') }}
          </v-btn>
        </div>
      </div>

      <div v-show="filtersOpen || activeExtraFilterCount > 0" class="training-datasets__filters-bar">
        <v-select
          v-model="statusFilter"
          :items="statusFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_core.datasetList.filters.status', '状态')"
          class="toolbar-filter"
        />
        <v-select
          v-model="governanceFilter"
          :items="governanceFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_core.datasetList.filters.governance', '治理状态')"
          class="toolbar-filter"
        />
        <v-select
          v-model="recentFilter"
          :items="recentFilterItems"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :label="t('training_core.datasetList.filters.recent', '最近更新')"
          class="toolbar-filter"
        />
        <v-btn
          color="default"
          variant="text"
          size="small"
          rounded="lg"
          prepend-icon="mdi-filter-off-outline"
          :disabled="!hasActiveFilter"
          :aria-label="t('training_core.datasetList.actions.clearFilters', '清除筛选')"
          @click="clearFilters"
        >
          {{ t('training_core.datasetList.actions.clearFilters', '清除筛选') }}
        </v-btn>
      </div>
    </div>



    <v-alert v-if="indexRefreshFailed" type="warning" variant="tonal" density="compact" class="mb-3">
      {{ t('training_core.datasetList.messages.indexDelayed', '文件索引尚未完成，请刷新重试') }}
    </v-alert>

    <template v-if="props.active && projectId">
      <component
        v-for="source in progressSources"
        :key="[projectId, source.provider, submittedRuns[source.provider]].join(':')"
        :is="source.component"
        :project-id="projectId"
        :submitted-run-id="submittedRuns[source.provider]"
        embedded
        cards-only
        @import-cards="(cards: DatasetImportCardItem[], pid: string) => setImportCards(source.provider, cards, pid)"
        @activity="setActivity(source.provider, $event)"
        @completed="load"
      />
    </template>

    <div v-if="hubEntries.length || loading" class="training-datasets__content">
      <section v-if="viewMode === 'cards'" class="training-datasets__hub-grid" aria-live="polite">
        <PluginStateView
          v-if="loading && !hubEntries.length"
          state="loading"
          skeleton-variant="cards"
          :skeleton-rows="6"
          style="grid-column: 1 / -1;"
        />
        <template v-for="entry in hubEntries" :key="entry.key">
        <DatasetImportCard v-if="entry.kind === 'import'" :item="entry.card" @edit="openImportEdit" />
        <article v-else v-for="item in entry.kind === 'dataset' ? [entry.dataset] : []"
          class="dataset-hub-card"
        >
          <div class="dataset-hub-card__head">
            <div class="dataset-hub-card__identity">
              <div class="dataset-hub-card__icon" aria-hidden="true">
                <v-icon size="17">mdi-database-outline</v-icon>
              </div>
              <div class="dataset-hub-card__titles">
                <div class="dataset-hub-card__title-row">
                  <button type="button" class="dataset-hub-card__name dataset-name-link" :title="item.name" @click="openDetail(item)">
                    {{ item.name }}
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div class="dataset-hub-card__metrics">
            <span class="dataset-hub-metric">
              {{ formatNumber(item.latest_file_count) }} {{ t('training_core.datasetList.units.files', '个文件') }}
            </span>
            <span class="dataset-hub-card__dot" aria-hidden="true">·</span>
            <span class="dataset-hub-metric">{{ formatSize(item.latest_size_bytes) }}</span>
            <span class="dataset-hub-card__dot" aria-hidden="true">·</span>
            <span class="dataset-hub-metric">{{ item.version_count }} {{ t('training_core.datasetList.units.versions', '个版本') }}</span>
            <span class="dataset-hub-card__dot" aria-hidden="true">·</span>
            <span class="dataset-hub-metric">{{ formatNumber(item.referenced_job_count) }} {{ t('training_core.datasetList.headers.referencedJobs', '被任务引用') }}</span>
          </div>

          <footer class="dataset-hub-card__footer">
            <DatasetRowActions
              :can-write="canWrite"
              :can-govern="canGovern"
              :busy="Boolean(deletingDatasetId)"
              :pending-upload="!item.latest_version"
              @details="openDetail(item)"
              @delete="onDelete(item)"
              @browse="openResourceExplorer(item)"
              @compare="openCompare(item)"
              @governance="openGovernance(item)"
              @new-version="openNewVersion(item)"
              @copy="copyLatestVersionId(item)"
            />
          </footer>
        </article>
        </template>
      </section>

      <v-card variant="outlined" class="datasets-table-card" :class="{ 'datasets-table-card--desktop-hidden': viewMode === 'cards' }">
        <section ref="tablePanel" v-show="viewMode === 'table'" class="training-datasets__table-panel d-none d-md-block">
        <v-data-table
          :items="filteredDatasets"
          :headers="headers"
          :loading="loading && filteredDatasets.length === 0"
          :items-per-page="datasetPageSize"
          density="comfortable"
          item-value="id"
          show-expand
          :expanded="renderedExpandedIds"
          @update:page="settleExpansion"
          @update:items-per-page="settleExpansion"
          @update:sort-by="settleExpansion"
          :class="['custom-datasets-table', 'sm-list-table', 'sm-list-table--page', { 'custom-datasets-table--compact': compactDesktop }]"
          :style="{ '--dataset-actions-width': canWrite ? '184px' : '128px' }"
        >
        <template #body.prepend>
          <tr v-for="card in filteredImportCards" :key="card.id">
            <td :colspan="headers.length"><DatasetImportCard :item="card" compact @edit="openImportEdit" /></td>
          </tr>
        </template>
        <template #loading>
          <PluginStateView state="loading" skeleton-variant="table-rows" :skeleton-rows="5" :columns="headers.length + 1" />
        </template>
        <template #[`item.name`]="{ item }">
          <div class="d-flex align-center py-2 dataset-name-cell">
            <div class="dataset-icon-box me-3">
              <v-icon size="18">mdi-database</v-icon>
            </div>
            <div class="d-flex flex-column dataset-name-content">
              <button type="button" class="text-subtitle-2 font-weight-bold dataset-name-text dataset-name-link" @click.stop="openDetail(item)">{{ item.name }}</button>
              <span class="text-caption text-medium-emphasis dataset-name-meta">
                <span :class="['status-dot', item.archived ? 'status-dot--archived' : 'status-dot--active']" aria-hidden="true"></span>
                {{ item.archived ? t('training_core.datasetList.status.archived', '已归档') : datasetIndex.isPending(item.id) ? t('training_core.datasetList.status.indexing', '索引中') : t('training_core.datasetList.status.available', '可用') }}
                <span aria-hidden="true"> · </span>
                {{ item.version_count }} {{ t('training_core.datasetList.units.versions', '个版本') }}
              </span>
            </div>
          </div>
        </template>

        <template #[`item.default_branch_name`]="{ item }">
          <span class="dataset-branch">{{ item.default_branch_name || t('training_core.common.empty', '-') }}</span>
        </template>

        <template #[`item.latest_version`]="{ item }">
          <button
            v-if="item.latest_version"
            type="button"
            class="dataset-version-link"
            :title="t('training_core.datasetList.tooltips.copyLatestVersion', '复制最新版本 ID')"
            @click.stop="copyLatestVersionId(item)"
          >
            {{ item.latest_version }}
          </button>
          <span v-else class="text-medium-emphasis">{{ t('training_core.common.empty', '-') }}</span>
        </template>

        <template #[`item.latest_file_count`]="{ item }">
          <div class="dataset-volume-cell">
            <strong>{{ formatNumber(item.latest_file_count) }}</strong>
            <span class="text-caption text-medium-emphasis">{{ formatSize(item.latest_size_bytes) }}</span>
          </div>
        </template>

        <template #[`item.governance`]="{ item }">
          <div class="dataset-governance-cell">
            <span :class="['governance-status', governanceTone(item.governance.schema)]">
              <v-icon size="13">{{ governanceIcon(item.governance.schema) }}</v-icon>
              {{ t('training_core.datasetList.governance.schema', 'Schema') }}
            </span>
            <span :class="['governance-status', governanceTone(item.governance.profile)]">
              <v-icon size="13">{{ governanceIcon(item.governance.profile) }}</v-icon>
              {{ t('training_core.datasetList.governance.profile', 'Profile') }}
            </span>
          </div>
        </template>

        <template #[`item.quality_status`]="{ item }">
          <v-chip
            size="small"
            :color="governanceColor(item.governance.quality)"
            variant="tonal"
            class="governance-chip"
            :class="{ 'governance-chip--neutral': governanceColor(item.governance.quality) === 'secondary' }"
          >
            <v-icon start size="13">{{ governanceIcon(item.governance.quality) }}</v-icon>
            {{ governanceLabel(item.governance.quality) }}
          </v-chip>
        </template>

        <template #[`item.referenced_job_count`]="{ item }">
          <span class="dataset-job-count">{{ formatNumber(item.referenced_job_count) }}</span>
        </template>

        <template #[`item.updated_at`]="{ item }">
          <div class="dataset-updated-cell">
            <span>{{ formatTime(item.updated_at || item.created_at) }}</span>
          </div>
        </template>

        <template #[`item.actions`]="{ item }">
          <DatasetRowActions :can-write="canWrite" :can-govern="canGovern" :busy="Boolean(deletingDatasetId)" :pending-upload="!item.latest_version"
            @details="openDetail(item)" @delete="onDelete(item)" @browse="openResourceExplorer(item)"
            @compare="openCompare(item)" @governance="openGovernance(item)" @new-version="openNewVersion(item)" @copy="copyLatestVersionId(item)" />
        </template>

        <template #[`item.data-table-expand`]="{ item }">
          <v-btn
            icon="mdi-chevron-down"
            size="small"
            variant="text"
            color="primary"
            @click.stop="toggleExpanded(item.id)"
            class="expand-toggle-btn"
            :class="{ 'expand-toggle-btn--expanded': expandedIds.includes(item.id) }"
            :aria-expanded="expandedIds.includes(item.id)"
            :aria-controls="`dataset-versions-${item.id}`"
            :aria-label="expandedIds.includes(item.id) ? t('training_core.datasetList.tooltips.collapseVersions', '收起版本历史') : t('training_core.datasetList.tooltips.expandVersions', '展开版本历史')"
            :title="expandedIds.includes(item.id) ? t('training_core.datasetList.tooltips.collapseVersions', '收起版本历史') : t('training_core.datasetList.tooltips.expandVersions', '展开版本历史')"
          />
        </template>

        <template #expanded-row="{ columns, item }">
          <tr>
            <td :colspan="columns.length" class="training-datasets__versions-cell">
              <DatasetExpansionRegion :id="`dataset-versions-${item.id}`" :expanded="visibleExpandedIds.includes(item.id)"
                :inert="!expandedIds.includes(item.id)" @collapsed="finishCollapse(item.id)">
                  <div class="training-datasets__versions-body"><DatasetVersions :dataset="item" :project-id="projectId" /></div>
              </DatasetExpansionRegion>
            </td>
          </tr>
        </template>
        </v-data-table>
        </section>

        <section class="training-datasets__mobile-list d-md-none" aria-live="polite">
        <v-progress-linear v-if="loading" indeterminate color="primary" class="mb-3" />
        <DatasetImportCard v-for="card in filteredImportCards" :key="card.id" :item="card" @edit="openImportEdit" />
        <v-card
          v-for="(item, index) in filteredDatasets"
          :key="datasetEntryKey(item, index)"
          variant="outlined"
          class="training-datasets__mobile-card"
        >
          <div class="training-datasets__mobile-card-heading">
            <div class="training-datasets__mobile-card-title-wrap">
              <div class="dataset-icon-box" aria-hidden="true">
                <v-icon size="18">mdi-database</v-icon>
              </div>
              <button type="button" class="dataset-name-link training-datasets__mobile-card-title" @click="openDetail(item)">
                {{ item.name }}
              </button>
            </div>
          </div>

          <dl class="training-datasets__mobile-card-meta">
            <div>
              <dt>{{ t('training_core.datasetList.headers.status', '状态') }}</dt>
              <dd>
                <span :class="['status-dot', item.archived ? 'status-dot--archived' : 'status-dot--active']" aria-hidden="true"></span>
                {{ item.archived ? t('training_core.datasetList.status.archived', '已归档') : datasetIndex.isPending(item.id) ? t('training_core.datasetList.status.indexing', '索引中') : t('training_core.datasetList.status.available', '可用') }}
              </dd>
            </div>
            <div>
              <dt>{{ t('training_core.datasetList.headers.latestVersion', '最新版本') }}</dt>
              <dd>{{ item.latest_version || t('training_core.common.empty', '-') }}</dd>
            </div>
            <div>
              <dt>{{ t('training_core.datasetList.headers.defaultBranch', '默认分支') }}</dt>
              <dd>{{ item.default_branch_name || t('training_core.common.empty', '-') }}</dd>
            </div>
            <div>
              <dt>{{ t('training_core.datasetList.headers.dataVolume', '数据量') }}</dt>
              <dd>{{ formatNumber(item.latest_file_count) }} {{ t('training_core.datasetList.units.files', '个文件') }} · {{ formatSize(item.latest_size_bytes) }}</dd>
            </div>
            <div>
              <dt>{{ t('training_core.datasetList.headers.governance', '治理状态') }}</dt>
              <dd class="dataset-governance-mobile">
                <v-chip
                  size="x-small"
                  :color="governanceColor(item.governance.quality)"
                  variant="tonal"
                  :class="{ 'governance-chip--neutral': governanceColor(item.governance.quality) === 'secondary' }"
                >
                  {{ governanceLabel(item.governance.quality) }}
                </v-chip>
              </dd>
            </div>
            <div>
              <dt>{{ t('training_core.datasetList.headers.updatedAt', '最近更新') }}</dt>
              <dd><v-icon size="small" class="me-1">mdi-clock-outline</v-icon>{{ formatTime(item.updated_at || item.created_at) }}</dd>
            </div>
          </dl>

          <div class="training-datasets__mobile-card-actions">
            <DatasetRowActions class="sm-row-actions--start" :can-write="canWrite" :can-govern="canGovern" :busy="Boolean(deletingDatasetId)" :pending-upload="!item.latest_version"
              @details="openDetail(item)" @delete="onDelete(item)" @browse="openResourceExplorer(item)"
              @compare="openCompare(item)" @governance="openGovernance(item)" @new-version="openNewVersion(item)" @copy="copyLatestVersionId(item)" />
          </div>
        </v-card>
        </section>
      </v-card>

    </div>

    <TrainingLoadState
      v-else-if="loadError"
      surface
      class="mt-4"
      :title="loadError"
      :loading="loading"
      @retry="load"
    />

    <div v-else-if="hasActiveFilter" class="training-datasets__empty mt-4">
      <StateIllustration name="no-search-results" />
      <h3 class="text-h6 mt-2">{{ t('training_core.datasetList.empty.noMatchTitle', '未找到匹配的数据集') }}</h3>
      <p class="text-body-2 text-medium-emphasis">{{ t('training_core.datasetList.empty.noMatchText', '尝试更换关键词重新搜索') }}</p>
    </div>

    <div v-else-if="!loadError && !hasActiveImports" class="training-datasets__empty mt-4">
      <StateIllustration name="no-datasets" />
      <h3 class="text-h6 mt-2">{{ t('training_core.datasetList.empty.noDataTitle', '还没有数据集') }}</h3>
      <p class="text-body-2 text-medium-emphasis">{{ t('training_core.datasetList.empty.noDataText', '数据集承载训练所需的数据，可以通过 SFTP / Git / Web 上传') }}</p>
      <v-btn v-if="canWrite" color="primary" prepend-icon="mdi-plus" class="mt-3" @click="openCreate()">{{ t('training_core.datasetList.actions.create', '新建数据集') }}</v-btn>
    </div>

    <DatasetUploadDialog
      v-if="canWrite && props.active"
      v-model="uploadDialog.show"
      :mode="uploadDialog.mode"
      :dataset="uploadDialog.dataset"
      :resume="uploadDialog.mode === 'new-version' && !uploadDialog.dataset?.latest_version"
      :project-id="projectId"
      @committed="onUploadCommitted"
    />

    <DatasetImportDialog
      v-if="canWrite"
      v-model="importDialog"
      :edit-seed="importEditSeed"
      :project-id="projectId"
      @imported="onImported"
    />

    <DatasetImportJobsPanel
      v-if="projectId && props.active"
      :key="projectId"
      ref="importJobs"
      cards-only
      :submitted-job-id="submittedRuns.hf || submittedRuns.modelscope"
      @import-cards="(cards, pid) => setImportCards('host', cards, pid)"
      @completed="load"
      :project-id="projectId"
      :can-write="canWrite"
    />
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { readComponentMeta, type DatasetImportCardItem, type DatasetImportEditSeed, type PluginComponentLoaderHost } from './utils/importComponents.ts'
import { inject, shallowRef, type Component, ref, computed, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { PluginStateView } from '@tenon/plugin-ui'
import { useTrainingApi, trainingApiErrorStatus } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { loadDatasetList } from './composables/loadDatasetList.ts'
import { useDatasetDelete } from './composables/useDatasetDelete.ts'
import DatasetVersions from './components/DatasetVersions.vue'
import DatasetExpansionRegion from './components/DatasetExpansionRegion.vue'
import { useDatasetExpansion } from './composables/useDatasetExpansion.ts'
import { useDatasetIndexRefresh } from './composables/useDatasetIndexRefresh.ts'
import DatasetUploadDialog from './components/DatasetUploadDialog.vue'
import DatasetImportDialog from './components/DatasetImportDialog.vue'
import DatasetImportCard from './components/DatasetImportCard.vue'
import DatasetImportJobsPanel from './components/DatasetImportJobsPanel.vue'
import DatasetRowActions from './components/DatasetRowActions.vue'
import TrainingLoadState from './components/TrainingLoadState.vue'
import { trainingRouteParam } from './utils/routeParams.ts'
import type { DatasetListItem as DatasetListItemContract } from './utils/datasetList.ts'
import { formatSize, formatTime } from './composables/useFormatting.ts'
import { useTrainingViewMode } from './composables/useTrainingViewMode.ts'

const props = withDefaults(defineProps<{ active?: boolean; embedded?: boolean }>(), { active: true, embedded: false })

const route = useRoute()
const router = useRouter()
const { apiCall, showSuccess, showError, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

interface ListResponse<TItem> {
  list?: TItem[]
}

// 保留页面边界的命名契约，同时让字段定义继续由 typed parser 统一维护。
interface DatasetListItem extends DatasetListItemContract {}


interface DataTableHeader {
  title: string
  key: string
  sortable?: boolean
  align?: 'start' | 'center' | 'end'
}

const datasets = ref<DatasetListItem[]>([])
const loading = ref(false)
const loadError = ref('')
const searchQuery = ref('')
type DatasetStatusFilter = 'all' | 'available' | 'archived'
type GovernanceFilter = 'all' | 'passed' | 'attention' | 'pending' | 'unconfigured' | 'unavailable'
type RecentFilter = 'all' | '24h' | '7d' | '30d'
const statusFilter = ref<DatasetStatusFilter>('all')
const governanceFilter = ref<GovernanceFilter>('all')
const recentFilter = ref<RecentFilter>('all')
const filtersOpen = ref(false)
type DatasetSortKey = 'updated_at' | 'version_count' | 'latest_size_bytes' | 'referenced_job_count' | 'name'
const viewMode = useTrainingViewMode('datasets', 'cards')
const sortBy = ref<DatasetSortKey>('updated_at')
const activeExtraFilterCount = computed(() =>
  Number(statusFilter.value !== 'all')
  + Number(governanceFilter.value !== 'all')
  + Number(recentFilter.value !== 'all'),
)

interface UploadState {
  show: boolean
  mode: 'create' | 'new-version'
  dataset: DatasetListItem | null
}
const uploadDialog = ref<UploadState>({ show: false, mode: 'create', dataset: null })
const importDialog = ref(false)
const importEditSeed = shallowRef<DatasetImportEditSeed | null>(null)
function openImport() { importEditSeed.value = null; importDialog.value = true }
function openImportEdit(seed: DatasetImportEditSeed) { importEditSeed.value = seed; importDialog.value = true }

const importHost = inject<PluginComponentLoaderHost | null>('pluginFrontendHost', null)
const progressSources = shallowRef<{ provider: string; component: Component }[]>([])
const submittedRuns = ref<Record<string, string>>(
  typeof route.query.importProvider === 'string' && typeof route.query.importRunId === 'string'
    ? { [route.query.importProvider]: route.query.importRunId } : {},
)
const importCardsBySource = shallowRef<Record<string, DatasetImportCardItem[]>>({})
const settledImportIds = ref(new Set<string>())
const importPositions = ref<Record<string, number>>({})
const completedDatasetPositions = ref<Record<string, number>>({})
watch(sortBy, () => { importPositions.value = {}; completedDatasetPositions.value = {} })

function setImportCards(source: string, cards: DatasetImportCardItem[], pid: string) {
  if (pid !== projectId.value || !props.active) return
  for (const card of cards) {
    if (card.status !== 'completed') {
      settledImportIds.value.delete(card.id)
      if (!(card.id in importPositions.value)) importPositions.value[card.id] = timestampFor({ updated_at: card.updatedAt })
    }
  }
  importCardsBySource.value = { ...importCardsBySource.value, [source]: cards }
}
const visibleImportCards = computed(() => Object.values(importCardsBySource.value).flat().filter(card => {
  return card.status !== 'completed' || (!settledImportIds.value.has(card.id) && !datasets.value.some(dataset => card.versionId && dataset.latest_version_id === card.versionId))
}))
const filteredImportCards = computed(() => {
  const q = (searchQuery.value ?? '').trim().toLowerCase()
  if (statusFilter.value !== 'all' || governanceFilter.value !== 'all') return []
  return visibleImportCards.value.filter(card =>
    (!q || [card.name, card.provider, card.version].some(value => value.toLowerCase().includes(q)))
    && isWithinRecentWindow({ updated_at: card.updatedAt }, recentFilter.value))
})
const importActivity = ref<Record<string, boolean>>({})
const hasActiveImports = computed(() => Object.values(importActivity.value).some(Boolean))

function setActivity(provider: string, active: boolean) {
  importActivity.value[provider] = active === true
}

async function loadProgressSources() {
  if (!importHost?.listComponents || !importHost.loadComponent) return
  const pages = await importHost.listComponents('page').catch(() => null)
  if (!Array.isArray(pages)) return
  const sources: typeof progressSources.value = []
  for (const page of pages) {
    const meta = readComponentMeta(page)
    const provider = meta?.props?.external_import_progress
    if (!meta || typeof provider !== 'string' || !provider || sources.some(item => item.provider === provider)) continue
    if (typeof meta.required_permission === 'string' && meta.required_permission && !hasPermission(meta.required_permission)) continue
    const component = await importHost.loadComponent(meta.plugin_id!, meta.entry_file!, meta).catch(() => null)
    if (component) sources.push({ provider, component })
  }
  progressSources.value = sources
}
const importJobs = ref<{ refresh: () => Promise<void> } | null>(null)

const compactDesktop = ref(false)
const tablePanel = ref<HTMLElement | null>(null)
let tablePanelObserver: ResizeObserver | null = null

const headers = computed<DataTableHeader[]>(() => {
  const essential: DataTableHeader[] = [
    { title: t('training_core.datasetList.headers.name', '名称'), key: 'name' },
    { title: t('training_core.datasetList.headers.defaultBranch', '默认分支'), key: 'default_branch_name' },
    { title: t('training_core.datasetList.headers.latestVersion', '最新版本'), key: 'latest_version' },
    { title: t('training_core.datasetList.headers.dataVolume', '数据量'), key: 'latest_file_count' },
    { title: t('training_core.datasetList.headers.governance', '数据结构 / 概貌'), key: 'governance', sortable: false },
  ]
  const actions: DataTableHeader[] = [
    { title: '', key: 'actions', sortable: false, align: 'end' as const },
    { title: '', key: 'data-table-expand', sortable: false },
  ]
  if (compactDesktop.value) return [...essential, ...actions]
  return [
    ...essential,
    { title: t('training_core.datasetList.headers.quality', '质量状态'), key: 'quality_status', sortable: false },
    { title: t('training_core.datasetList.headers.referencedJobs', '被任务引用'), key: 'referenced_job_count' },
    { title: t('training_core.datasetList.headers.updatedAt', '最近更新'), key: 'updated_at' },
    ...actions,
  ]
})

const projectId = computed(() => trainingRouteParam(route, 'projectId'))
const canWrite = computed(() => hasPermission('plugin.training-core.dataset.write'))
const canGovern = computed(() => hasPermission('plugin.training-core.dataset.governance.read'))
const { deletingDatasetId, onDelete } = useDatasetDelete({
  projectId, datasets, canWrite, readGeneration: () => listRequestSerial, reload: load,
})

const statusFilterItems = computed(() => [
  { title: t('training_core.datasetList.filters.all', '全部状态'), value: 'all' as const },
  { title: t('training_core.datasetList.status.available', '可用'), value: 'available' as const },
  { title: t('training_core.datasetList.status.archived', '已归档'), value: 'archived' as const },
])

const governanceFilterItems = computed(() => [
  { title: t('training_core.datasetList.filters.allGovernance', '全部治理状态'), value: 'all' as const },
  { title: t('training_core.datasetList.governance.passed', '质量通过'), value: 'passed' as const },
  { title: t('training_core.datasetList.governance.attention', '需要关注'), value: 'attention' as const },
  { title: t('training_core.datasetList.governance.pending', '待检查'), value: 'pending' as const },
  { title: t('training_core.datasetList.governance.unconfigured', '未配置'), value: 'unconfigured' as const },
  { title: t('training_core.datasetList.governance.unavailable', '不可用'), value: 'unavailable' as const },
])

const recentFilterItems = computed(() => [
  { title: t('training_core.datasetList.filters.allRecent', '全部时间'), value: 'all' as const },
  { title: t('training_core.datasetList.filters.recent24h', '最近 24 小时'), value: '24h' as const },
  { title: t('training_core.datasetList.filters.recent7d', '最近 7 天'), value: '7d' as const },
  { title: t('training_core.datasetList.filters.recent30d', '最近 30 天'), value: '30d' as const },
])

const sortItems = computed(() => [
  { title: t('training_core.datasetList.sort.updatedAt', '最近更新'), value: 'updated_at' as const },
  { title: t('training_core.datasetList.sort.versionCount', '最多版本'), value: 'version_count' as const },
  { title: t('training_core.datasetList.sort.sizeBytes', '体积最大'), value: 'latest_size_bytes' as const },
  { title: t('training_core.datasetList.sort.referencedJobs', '最多引用'), value: 'referenced_job_count' as const },
  { title: t('training_core.datasetList.sort.name', '名称 A-Z'), value: 'name' as const },
])

// Vuetify clearable 清空时把 model 置为 null（非 ''），读取前需归一为字符串
const hasActiveFilter = computed(() => Boolean((searchQuery.value ?? '').trim()) || statusFilter.value !== 'all' || governanceFilter.value !== 'all' || recentFilter.value !== 'all')

const filteredDatasets = computed<DatasetListItem[]>(() => {
  const q = (searchQuery.value ?? '').trim().toLowerCase()
  const matched = datasets.value.filter(
    (item) => {
      if (filteredImportCards.value.some(card => card.targetDatasetId === item.id || (!item.latest_version_id && card.datasetId === item.id))) return false
      const matchesSearch = !q || item.name.toLowerCase().includes(q)
      const matchesStatus = statusFilter.value === 'all'
        || (statusFilter.value === 'archived' ? item.archived : !item.archived)
      const matchesGovernance = governanceFilter.value === 'all'
        || item.governance.quality === governanceFilter.value
        || item.governance.schema === governanceFilter.value
        || item.governance.profile === governanceFilter.value
      const matchesRecent = isWithinRecentWindow(item, recentFilter.value)
      return matchesSearch && matchesStatus && matchesGovernance && matchesRecent
    },
  )
  return [...matched].sort((a, b) => {
    if (sortBy.value === 'name') return a.name.localeCompare(b.name)
    if (sortBy.value === 'version_count') return (b.version_count || 0) - (a.version_count || 0)
    if (sortBy.value === 'latest_size_bytes') return (b.latest_size_bytes || 0) - (a.latest_size_bytes || 0)
    if (sortBy.value === 'referenced_job_count') return (b.referenced_job_count || 0) - (a.referenced_job_count || 0)
    return timestampFor(b) - timestampFor(a)
  })
})

type HubEntry = { kind: 'dataset'; key: string; dataset: DatasetListItem } | { kind: 'import'; key: string; card: DatasetImportCardItem }
const hubEntries = computed<HubEntry[]>(() => {
  const entries: HubEntry[] = [
    ...filteredDatasets.value.map(dataset => ({ kind: 'dataset' as const, key: 'dataset:' + dataset.id, dataset })),
    ...filteredImportCards.value.map(card => ({ kind: 'import' as const, key: 'import:' + card.id, card })),
  ]
  return entries.sort((a, b) => {
    if (sortBy.value === 'name') return (a.kind === 'dataset' ? a.dataset.name : a.card.name).localeCompare(b.kind === 'dataset' ? b.dataset.name : b.card.name)
    if (sortBy.value === 'updated_at') {
      const position = (entry: HubEntry) => entry.kind === 'dataset'
        ? completedDatasetPositions.value[entry.dataset.id] ?? timestampFor(entry.dataset)
        : importPositions.value[entry.card.id] ?? timestampFor({ updated_at: entry.card.updatedAt })
      return position(b) - position(a)
    }
    return Number(a.kind === 'import') - Number(b.kind === 'import')
  })
})
/**
 * 表格每页条数。
 *
 * 数据集列表本身就是整页加载（`loadDatasetList` 已翻完所有分页），默认的
 * 每页 10 条会把新上传的数据集排到第 2 页，用户上传成功后看不到自己的
 * 记录。这里按实际条目数展开，避免出现“上传成功但列表里找不到”的错觉。
 */
const datasetPageSize = computed(() => Math.max(filteredDatasets.value.length, 10))

const { activeIds: expandedIds, renderedIds: renderedExpandedIds, visibleIds: visibleExpandedIds, toggle: toggleExpanded, afterLeave: finishCollapse, reset: resetExpansion, settle: settleExpansion } = useDatasetExpansion(computed(() => filteredDatasets.value.map(item => item.id)))


function clearFilters(): void {
  searchQuery.value = ''
  statusFilter.value = 'all'
  governanceFilter.value = 'all'
  recentFilter.value = 'all'
}

function timestampFor(item: Pick<DatasetListItem, 'updated_at' | 'created_at'>): number {
  const value = Date.parse(item.updated_at || item.created_at || '')
  return Number.isFinite(value) ? value : 0
}

function isWithinRecentWindow(item: Pick<DatasetListItem, 'updated_at' | 'created_at'>, filter: RecentFilter): boolean {
  if (filter === 'all') return true
  const updatedAt = timestampFor(item)
  if (!updatedAt) return false
  const hours = filter === '24h' ? 24 : filter === '7d' ? 24 * 7 : 24 * 30
  return Date.now() - updatedAt <= hours * 60 * 60 * 1000
}

function formatNumber(value: number): string {
  return new Intl.NumberFormat().format(value)
}

function governanceLabel(value: string): string {
  const key = ['passed', 'attention', 'pending', 'unconfigured', 'unavailable'].includes(value) ? value : 'unavailable'
  return t(`training_core.datasetList.governance.${key}`, value)
}

function governanceColor(value: string): string {
  if (value === 'passed' || value === 'available' || value === 'complete') return 'success'
  if (value === 'attention') return 'warning'
  if (value === 'pending') return 'info'
  return 'secondary'
}

function governanceTone(value: string): string {
  return `governance-status--${governanceColor(value)}`
}

function governanceIcon(value: string): string {
  if (value === 'passed' || value === 'available' || value === 'complete') return 'mdi-check-circle'
  if (value === 'attention') return 'mdi-alert-outline'
  if (value === 'pending') return 'mdi-clock-outline'
  return 'mdi-minus-circle-outline'
}

function datasetEntryKey(item: DatasetListItem, index: number): string {
  return item.id || `${item.name}-${index}`
}

/** 加载项目下的数据集列表。 */
let listRequestSerial = 0
async function load(): Promise<void> {
  const requestSerial = ++listRequestSerial
  const pid = projectId.value
  if (!pid) return
  loading.value = true
  loadError.value = ''
  try {
    const items = await loadDatasetList(apiCall, pid, () => requestSerial === listRequestSerial)
    if (requestSerial !== listRequestSerial) return
    datasets.value = items
    for (const card of Object.values(importCardsBySource.value).flat()) {
      if (card.status === 'completed') {
        const dataset = items.find(item => (card.datasetId && item.id === card.datasetId) || (card.versionId && item.latest_version_id === card.versionId))
        if (dataset && card.id in importPositions.value) completedDatasetPositions.value[dataset.id] = importPositions.value[card.id]
        settledImportIds.value.add(card.id)
      }
    }
    indexRefreshFailed.value = false
  } catch (err: unknown) {
    if (requestSerial !== listRequestSerial) return
    datasets.value = []
    loadError.value = trainingApiErrorStatus(err) === 403
      ? t('training_core.datasetList.errors.forbidden', '无权访问该项目的数据集。')
      : t('training_core.datasetList.errors.load', '数据集加载失败，请稍后重试。')
  }
  finally { if (requestSerial === listRequestSerial) loading.value = false }
}

/** 打开创建数据集上传对话框。 */
function openCreate(): void {
  if (!canWrite.value) return
  uploadDialog.value = { show: true, mode: 'create', dataset: null }
}

/** 打开指定数据集的新版本上传对话框。 */
function openNewVersion(item: DatasetListItem): void {
  if (!canWrite.value) return
  uploadDialog.value = { show: true, mode: 'new-version', dataset: item }
}

/** 跳转到数据集详情页。 */
function openDetail(item: DatasetListItem): void {
  if (!item?.id) return
  router.push({ path: `/plugins/training-core/datasets/${item.id}`, query: { projectId: projectId.value } })
}

/** 跳转到数据集资源浏览页。 */
function openResourceExplorer(item: DatasetListItem): void {
  if (!item?.id) return
  const query: Record<string, string> = { projectId: projectId.value }
  if (item.latest_version_id) query.versionId = item.latest_version_id
  router.push({ path: `/plugins/training-core/datasets/${item.id}/resources`, query })
}

function openCompare(item: DatasetListItem): void {
  if (!item?.id) return
  router.push({ path: `/plugins/training-core/datasets/${item.id}/compare`, query: { projectId: projectId.value } })
}

function openGovernance(item: DatasetListItem): void {
  if (!item?.id) return
  router.push({ path: `/plugins/training-core/datasets/${item.id}`, query: { projectId: projectId.value, governanceTab: 'profile' } })
}

async function copyLatestVersionId(item: DatasetListItem): Promise<void> {
  const scope = projectId.value
  const generation = listRequestSerial
  const current = () => projectId.value === scope && listRequestSerial === generation
  try {
    let latest = item.latest_version_id
    if (!latest) {
      const response = await apiCall<ListResponse<{ id: string }>>(
        c => c.get<ListResponse<{ id: string }>>(trainingEndpoints.projects.datasetVersions(scope, item.id, { page: 1, pageSize: 1 })),
        { silent: true },
      )
      const list = response?.list || []
      latest = list.length ? String(list[0]?.id || '') : ''
    }
    if (!current()) return
    if (!latest || !navigator.clipboard) throw new Error('Dataset version copy unavailable')
    await navigator.clipboard.writeText(String(latest))
    if (current()) showSuccess(t('training_core.datasetList.messages.versionIdCopied', '已复制最新版本 ID'))
  } catch { if (current()) showError(t('training_core.datasetList.messages.copyFailed', '无法复制版本 ID，请重试')) }
}

/** 上传提交成功后刷新列表。 */
const datasetIndex = useDatasetIndexRefresh(apiCall, projectId, computed(() => props.active), load)
const indexRefreshFailed = datasetIndex.failed
function onUploadCommitted(value: Record<string, unknown> | null): void {
  datasetIndex.track(value)
  showSuccess(t('training_core.datasetList.messages.uploaded', '数据集已上传'))
  uploadDialog.value.show = false
  load()
}

/** 外部导入完成后刷新列表并提示。 */
function onImported(result: {
  dataset_id?: string
  version_id?: string
  total_files?: number
  provider?: string
  run_id?: string
}): void {
  // 导入是异步排队：此处只表示任务已受理，下载尚未开始。用「完成」会误导
  // 用户以为已有数据可用，真失败时也不会再被告知。
  if (result.run_id) {
    if (result.provider) submittedRuns.value[result.provider] = result.run_id
    showSuccess(t(
      'training_core.datasetList.messages.externalImportStarted',
      '导入任务已提交，完成后会出现在列表中',
    ))
    load()
    return
  }
  if (result.dataset_id) {
    datasetIndex.track({ dataset_id: result.dataset_id, version_id: result.version_id })
  }
  showSuccess(t(
    'training_core.datasetList.messages.importStarted',
    '导入任务已提交，下载完成后会出现在列表中（共 {count} 个文件）',
    { count: result.total_files ?? 0 },
  ))
  load()
  importJobs.value?.refresh()
}

function syncCompactDesktop(): void {
  const tableWidth = tablePanel.value?.clientWidth ?? 0
  compactDesktop.value = tableWidth > 0 && tableWidth < 950
}

function observeTablePanel(): void {
  tablePanelObserver?.disconnect()
  if (!tablePanel.value) {
    compactDesktop.value = false
    return
  }
  tablePanelObserver = new ResizeObserver(syncCompactDesktop)
  tablePanelObserver.observe(tablePanel.value)
  syncCompactDesktop()
}

watch(() => props.active, active => { if (!active) { uploadDialog.value.show = false; importDialog.value = false } })

watch([projectId, () => props.active], ([pid, active], [previous]) => {
  importActivity.value = {}
  importCardsBySource.value = {}
  settledImportIds.value.clear()
  importPositions.value = {}
  completedDatasetPositions.value = {}
  if (pid !== previous) {
    submittedRuns.value = {}
    importDialog.value = false
    importEditSeed.value = null
    datasets.value = []
    ++listRequestSerial
  }
  if (active && pid === previous) void load()
})

onMounted(() => {
  void loadProgressSources()
  void nextTick(observeTablePanel)
  void load()
})

onBeforeUnmount(() => {
  ++listRequestSerial
  tablePanelObserver?.disconnect()
  tablePanelObserver = null
})

watch(tablePanel, () => { void nextTick(observeTablePanel) }, { flush: 'post' })
watch(viewMode, (mode) => { if (mode === 'table') void nextTick(syncCompactDesktop) })
watch(() => route.path, (n, o) => {
  if (n !== o) {
    datasets.value = []
    resetExpansion()
    uploadDialog.value.show = false
    void load()
  }
})
defineExpose({ refresh: () => load() })
</script>

<style scoped>
.datasets-table-card {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12)) !important;
  border-radius: var(--sm-radius, 8px) !important;
  box-shadow: var(--sm-shadow, none) !important;
  overflow: hidden;
}

.training-datasets {
  min-height: 0;
  margin: 0;
  padding: 0;
  background: transparent;
}

.training-datasets .v-card {
  background: rgb(var(--v-theme-surface));
}

.training-datasets__header,
.training-datasets__header-actions,
.training-datasets__toolbar {
  display: flex;
  align-items: center;
}

.training-datasets__header {
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 16px;
  margin-bottom: 16px;
}

.training-datasets :deep(.v-btn:not(.v-btn--icon):not(.v-tab):not(.v-btn-group > .v-btn)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-datasets__refresh-btn {
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}

.training-datasets__refresh-btn:hover {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.training-datasets__heading {
  display: flex;
  align-items: center;
  gap: 10px;
}

.training-datasets__title {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 18px;
  font-weight: 700;
  line-height: 1.35;
}

.training-datasets__header-actions {
  flex-wrap: wrap;
  gap: 8px;
}

.training-datasets__toolbar-wrap {
  display: grid;
  gap: 10px;
  margin-bottom: 14px;
}

.training-datasets__toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.training-datasets__toolbar .search {
  flex: 1 1 240px;
  max-width: 340px;
}

.training-datasets__toolbar .toolbar-filter--sort {
  flex: 0 1 164px;
  min-width: 140px;
}

.training-datasets__filter-toggle {
  height: 36px;
}

.training-datasets__filter-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 16px;
  height: 16px;
  margin-left: 5px;
  padding: 0 4px;
  border-radius: 999px;
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
  font-size: 10.5px;
  font-weight: 700;
}

.training-datasets__toolbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.training-datasets__view-toggle {
  height: 34px;
}

.training-datasets__filters-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.training-datasets__filters-bar .toolbar-filter {
  flex: 0 1 168px;
  min-width: 144px;
}

.training-datasets__content {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
  align-items: start;
}

.training-datasets__hub-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 12px;
}

.dataset-hub-card-skeleton {
  border-radius: var(--sm-radius, 8px);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
}

.dataset-hub-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
  padding: 14px 16px 10px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.dataset-hub-card:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
}

.dataset-hub-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.dataset-hub-card__identity {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
  flex: 1 1 auto;
}

.dataset-hub-card__icon {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 32px;
  width: 32px;
  height: 32px;
  border-radius: 7px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.1);
}

.dataset-hub-card__titles {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1 1 auto;
}

.dataset-hub-card__title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.dataset-hub-card__name {
  border: 0;
  padding: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  font-weight: 650;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dataset-hub-card__name:hover {
  color: rgb(var(--v-theme-primary));
  text-decoration: underline;
  text-underline-offset: 2px;
}

.dataset-hub-card__metrics {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 7px;
  padding: 2px 0;
}

.dataset-hub-card__dot {
  color: rgba(var(--v-theme-on-surface), 0.34);
}

.dataset-hub-metric {
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.dataset-hub-card__footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  margin-top: auto;
  padding-top: 8px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}

@media (min-width: 960px) {
  .datasets-table-card--desktop-hidden {
    display: none !important;
  }
}

.custom-datasets-table {
  background: transparent !important;
}

.custom-datasets-table :deep(.v-table__wrapper) {
  overflow-x: auto;
}

.custom-datasets-table :deep(table) {
  width: 100%;
  table-layout: fixed;
}

.custom-datasets-table :deep(th),
.custom-datasets-table :deep(td) {
  min-width: 0;
  overflow: hidden;
  padding-inline: 8px !important;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.custom-datasets-table :deep(th:first-child),
.custom-datasets-table :deep(td:first-child) {
  padding-left: 16px !important;
}

.custom-datasets-table :deep(th:nth-child(1)),
.custom-datasets-table :deep(td:nth-child(1)) {
  width: 220px !important;
}

.custom-datasets-table :deep(th:nth-child(2)),
.custom-datasets-table :deep(td:nth-child(2)) {
  width: 74px !important;
}

.custom-datasets-table :deep(th:nth-child(3)),
.custom-datasets-table :deep(td:nth-child(3)) {
  width: 76px !important;
}

.custom-datasets-table :deep(th:nth-child(4)),
.custom-datasets-table :deep(td:nth-child(4)) {
  width: 86px !important;
}

.custom-datasets-table :deep(th:nth-child(5)),
.custom-datasets-table :deep(td:nth-child(5)) {
  width: 118px !important;
}

.custom-datasets-table :deep(th:nth-child(6)),
.custom-datasets-table :deep(td:nth-child(6)) {
  width: 96px !important;
}

.custom-datasets-table :deep(th:nth-child(7)),
.custom-datasets-table :deep(td:nth-child(7)) {
  width: 68px !important;
}

.custom-datasets-table :deep(th:nth-child(8)),
.custom-datasets-table :deep(td:nth-child(8)) {
  width: 108px !important;
}

.custom-datasets-table :deep(th:nth-last-child(2)),
.custom-datasets-table :deep(td:nth-last-child(2)) {
  width: var(--dataset-actions-width, 184px) !important;
  position: sticky;
  right: 38px;
  z-index: 1;
  background: rgb(var(--v-theme-surface));
}

.custom-datasets-table :deep(th:last-child),
.custom-datasets-table :deep(td:last-child) {
  position: sticky;
  right: 0;
  z-index: 1;
  width: 38px !important;
  background: rgb(var(--v-theme-surface));
}

.training-datasets__mobile-list {
  display: grid;
  gap: 12px;
  padding: 12px;
  background: rgb(var(--v-theme-surface));
}

.training-datasets__mobile-card {
  min-width: 0;
  border-color: rgba(var(--v-theme-on-surface), 0.12) !important;
  background: rgb(var(--v-theme-surface)) !important;
  color: rgb(var(--v-theme-on-surface));
}

.training-datasets__mobile-card-heading,
.training-datasets__mobile-card-title-wrap,
.training-datasets__mobile-card-actions {
  display: flex;
  align-items: center;
}


.training-datasets__mobile-card-heading {
  justify-content: space-between;
  gap: 8px;
  padding: 14px 14px 10px;
}

.training-datasets__mobile-card-title-wrap {
  min-width: 0;
  gap: 10px;
}

.training-datasets__mobile-card-title {
  min-width: 0;
  overflow-wrap: anywhere;
  font-weight: 700;
}

.training-datasets__mobile-card-meta {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin: 0;
  padding: 0 14px 12px;
}

.training-datasets__mobile-card-meta > div {
  min-width: 0;
  padding: 9px 10px;
  border-radius: 8px;
  background: rgba(var(--v-theme-background), 0.58);
}

.training-datasets__mobile-card-meta dt {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.72rem;
  line-height: 1.3;
}

.training-datasets__mobile-card-meta dd {
  display: flex;
  align-items: center;
  min-width: 0;
  margin: 4px 0 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.86rem;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.dataset-governance-mobile {
  justify-content: flex-start;
}

.training-datasets__mobile-card-actions {
  justify-content: flex-end;
  gap: 4px;
  padding: 8px 10px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}
.dataset-name-link { border: 0; padding: 0; background: transparent; color: inherit; text-align: left; cursor: pointer; }
.dataset-name-link:hover { color: rgb(var(--v-theme-primary)); text-decoration: underline; }

.dataset-name-cell,
.dataset-name-content {
  min-width: 0;
}

.dataset-name-content,
.dataset-name-text {
  max-width: 170px;
}

.dataset-name-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dataset-name-meta {
  margin-top: 2px;
}

.dataset-branch,
.dataset-job-count {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
}

.dataset-version-link {
  border: 0;
  padding: 0;
  color: rgb(var(--v-theme-primary));
  background: transparent;
  cursor: pointer;
  font-weight: 600;
}

.dataset-version-link:hover {
  text-decoration: underline;
}

.dataset-volume-cell,
.dataset-updated-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.dataset-volume-cell strong {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
}

.dataset-governance-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
}

.governance-status {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border-radius: 5px;
  padding: 2px 6px;
  font-size: 0.72rem;
  line-height: 1.25;
}

.governance-status--success {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.12);
}

.governance-status--warning {
  color: rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), 0.14);
}

.governance-status--info {
  color: rgb(var(--v-theme-info));
  background: rgba(var(--v-theme-info), 0.12);
}

.governance-status--secondary {
  color: rgb(var(--v-theme-on-surface-variant));
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.governance-chip {
  max-width: 130px;
}

/* 中性治理状态（未配置/不可用）：主题 secondary 在亮色下是浅蓝 #5CBBF6，tonal chip 文字对比仅 ~2.0；
   与 .governance-status--secondary 的中性处理保持一致，改用 on-surface-variant + 8% 中性底。 */
.governance-chip--neutral {
  color: rgb(var(--v-theme-on-surface-variant)) !important;
  background: rgba(var(--v-theme-on-surface), 0.08) !important;
}

.custom-datasets-table :deep(tr:hover) {
  background-color: rgba(var(--v-theme-primary), 0.02) !important;
}

.dataset-icon-box {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 30px;
  width: 30px;
  height: 30px;
  border-radius: 7px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.1);
}

.dataset-name-text {
  font-size: 0.95rem;
  color: rgb(var(--v-theme-on-surface));
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

:deep(tr:hover) .dataset-name-text {
  color: rgb(var(--v-theme-primary));
}

.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
}

.status-dot--active {
  background-color: rgb(var(--v-theme-success));
}

.status-dot--archived {
  background-color: rgba(var(--v-theme-on-surface), 0.5);
}

.expand-toggle-btn :deep(.v-icon) {
  transition: transform 0.3s cubic-bezier(.4, 0, .2, 1);
}

.expand-toggle-btn--expanded :deep(.v-icon) { transform: rotate(180deg); }

.training-datasets__versions-body {
  padding: 16px;
  border-top: 1px solid rgba(var(--v-border-color), 0.06);
  border-bottom: 1px solid rgba(var(--v-border-color), 0.06);
}

@media (prefers-reduced-motion: reduce) {
  .expand-toggle-btn :deep(.v-icon) { transition-duration: 0.01ms; }
}

.training-datasets__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  min-height: 260px;
  padding: 44px 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  border-radius: var(--sm-radius, 8px);
  text-align: center;
  background-color: rgb(var(--v-theme-surface));
}

.training-datasets__versions-cell {
  background: rgba(var(--v-theme-background), 0.4);
  height: auto !important;
  padding: 0 !important;
  border: 0;
}

@media (max-width: 959px) {
  .training-datasets {
    margin: 0;
    padding: 0;
  }

  .training-datasets__hub-grid {
    display: none;
  }

  .datasets-table-card {
    background: transparent !important;
    border: 0 !important;
    box-shadow: none !important;
    overflow: visible;
  }

  .training-datasets__mobile-list {
    padding: 0;
    background: transparent;
  }

  .training-datasets__toolbar {
    flex-wrap: wrap;
  }

  .training-datasets__toolbar .search {
    flex: 1 1 100%;
    max-width: none;
  }

  .training-datasets__toolbar .toolbar-filter {
    flex: 1 1 150px;
    min-width: 140px;
  }
}

@media (max-width: 599px) {
  .training-datasets {
    padding: 0;
  }

  .training-datasets__header {
    align-items: flex-start;
    flex-direction: column;
  }

  .training-datasets__header-actions {
    width: 100%;
  }

  .training-datasets__header-actions > * {
    flex: 1 1 0;
  }

  .training-datasets__toolbar {
    align-items: stretch;
    flex-wrap: wrap;
  }

  .training-datasets__toolbar .search {
    max-width: none;
    flex-basis: 100%;
  }

  .training-datasets__toolbar .toolbar-filter {
    flex: 1 1 calc(50% - 12px);
    min-width: 0;
  }

  .training-datasets__toolbar > .v-btn {
    flex: 0 0 40px;
  }

  .training-datasets__mobile-card-meta {
    grid-template-columns: 1fr;
  }

}


.custom-datasets-table--compact :deep(.v-data-table__wrapper),
.custom-datasets-table--compact :deep(.v-table__wrapper) {
    overflow-x: auto !important;
  }

.custom-datasets-table--compact :deep(table) {
    min-width: 0 !important;
  }

.custom-datasets-table--compact :deep(.v-data-table__table) {
    width: 100% !important;
    min-width: 0 !important;
    max-width: 100% !important;
  }

.custom-datasets-table--compact :deep(th:nth-child(1)),
.custom-datasets-table--compact :deep(td:nth-child(1)) {
    width: auto !important;
  }

.custom-datasets-table--compact :deep(th:nth-child(2)),
.custom-datasets-table--compact :deep(td:nth-child(2)) {
    width: 90px !important;
  }

.custom-datasets-table--compact :deep(th:nth-child(3)),
.custom-datasets-table--compact :deep(td:nth-child(3)) {
    width: 100px !important;
  }

.custom-datasets-table--compact :deep(th:nth-child(4)),
.custom-datasets-table--compact :deep(td:nth-child(4)) {
    width: 90px !important;
  }

.custom-datasets-table--compact :deep(th:nth-child(5)),
.custom-datasets-table--compact :deep(td:nth-child(5)) {
    width: 118px !important;
  }

.custom-datasets-table--compact :deep(th:nth-last-child(2)),
.custom-datasets-table--compact :deep(td:nth-last-child(2)) {
    width: var(--dataset-actions-width, 184px) !important;
    position: static;
  }

.custom-datasets-table--compact :deep(th:last-child),
.custom-datasets-table--compact :deep(td:last-child) {
    width: 42px !important;
    position: static;
  }

.custom-datasets-table--compact .dataset-name-content,
.custom-datasets-table--compact .dataset-name-text {
  max-width: 210px;
}
</style>
