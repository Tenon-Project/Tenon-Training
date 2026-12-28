<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, shallowRef } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import ModelRegistryRowActions from './ModelRegistryRowActions.vue'
import type { ModelMetricValue, RegisteredModel } from '../types/modelRegistry.ts'

const props = defineProps<{
  items: RegisteredModel[]
  loading: boolean
  loadError: string
  canAdmin: boolean
  selectedId: string | null
  hideSelectedMobile?: boolean
}>()

const emit = defineEmits<{
  select: [model: RegisteredModel]
  delete: [model: RegisteredModel]
  retry: []
}>()

const { t } = useTrainingI18n()
const search = shallowRef<string | null>('')
type StageFilter = 'all' | 'none' | 'dev' | 'staging' | 'prod' | 'archived'
const stageFilter = shallowRef<StageFilter>('all')
const stageFilters: StageFilter[] = ['all', 'none', 'dev', 'staging', 'prod', 'archived']

const visibleItems = computed(() => {
  const query = (search.value ?? '').trim().toLocaleLowerCase()
  return props.items.filter(model => {
    const matchesQuery = !query
      || `${model.name} ${model.description} ${model.owner_display_name || ''}`.toLocaleLowerCase().includes(query)
    const stage = model.latest_version?.stage || 'none'
    const matchesStage = stageFilter.value === 'all' || stage === stageFilter.value
    return matchesQuery && matchesStage
  })
})

const hasFilters = computed(() => Boolean((search.value ?? '').trim()) || stageFilter.value !== 'all')

const headers = computed(() => [
  { title: t('training_core.modelRegistry.modelName'), key: 'name' },
  { title: t('training_core.modelRegistry.taskType'), key: 'task' },
  { title: t('training_core.modelRegistry.latestVersion'), key: 'latest_version_number' },
  { title: t('training_core.modelRegistry.stage'), key: 'stage' },
  { title: t('training_core.modelRegistry.sourceRun'), key: 'source_run' },
  { title: t('training_core.modelRegistry.primaryMetrics'), key: 'metrics' },
  { title: t('training_core.modelRegistry.owner'), key: 'owner' },
  { title: t('training_core.modelRegistry.updatedAt'), key: 'updated_at' },
  { title: t('training_core.common.actions.actions'), key: 'actions', sortable: false },
])

function visibilityLabel(visibility: RegisteredModel['visibility']): string {
  const knownVisibility = new Set(['private', 'project', 'public'])
  return knownVisibility.has(visibility)
    ? t(`training_core.modelRegistry.visibilityOptions.${visibility}`, visibility)
    : t('training_core.modelRegistry.visibilityOptions.unknown', '未知可见范围')
}

function latestStage(model: RegisteredModel): string {
  return model.latest_version?.stage || t('training_core.common.unset')
}

function stageLabel(stage: string): string {
  const knownStages = new Set(['none', 'dev', 'staging', 'prod', 'archived'])
  return knownStages.has(stage)
    ? t(`training_core.modelRegistry.stageOptions.${stage}`, stage)
    : t('training_core.modelRegistry.stageOptions.unknown', '未知阶段')
}

function stageColor(stage: string): string {
  if (stage === 'prod') return 'success'
  if (stage === 'staging') return 'info'
  if (stage === 'dev') return 'warning'
  if (stage === 'archived') return 'secondary'
  return 'default'
}

function stageFilterLabel(stage: StageFilter): string {
  if (stage === 'all') return t('training_core.modelRegistry.filters.all')
  return stageLabel(stage)
}

/**
 * 任务类型列文案。
 *
 * 注册模型契约目前没有独立的任务类型字段（`RegisteredModel` 只有 name/description/
 * visibility 等），既有约定是描述以 `·` 分隔时首段承载任务类型。因此这里**只在描述确实
 * 含有 `·` 分隔符时**才把首段当任务类型展示；否则回退为「未设置」占位——避免把整段描述
 * 伪装成任务类型（会与视觉稿的任务类型语义不符）。
 */
function taskLabel(model: RegisteredModel): string {
  const description = (model.description || '').trim()
  if (!description.includes('·')) return t('training_core.common.unset')
  const [task] = description.split('·')
  return task.trim() || t('training_core.common.unset')
}

function metricLabel(value: ModelMetricValue): string {
  if (value === null || value === '') return t('training_core.common.unset')
  return typeof value === 'number' ? String(value) : String(value)
}

function metricsLabel(model: RegisteredModel): string {
  const metrics = model.latest_version?.metrics || {}
  const first = Object.entries(metrics)[0]
  return first ? `${first[0]} ${metricLabel(first[1])}` : t('training_core.common.unset')
}

function sourceRunLabel(model: RegisteredModel): string {
  const name = model.latest_version?.source_run_name?.trim()
  return name ? (name.split('·')[0]?.trim() || name) : t('training_core.common.unset')
}

function ownerLabel(model: RegisteredModel): string {
  // The registry contract may only expose the owner id when a display name
  // is unavailable. Do not leak that internal identifier into the UI.
  return model.owner_display_name?.trim() || t('training_core.common.unset')
}

function formatTime(value?: string | null): string {
  if (!value) return t('training_core.common.unset')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? t('training_core.common.unset') : date.toLocaleDateString()
}

function formatDate(value?: string | null): string {
  if (!value) return t('training_core.common.unset')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? t('training_core.common.unset') : date.toISOString().slice(0, 10)
}
</script>

<template>
  <v-card class="model-registry-list" variant="outlined">
    <v-card-text class="pa-3 pa-md-4">
      <div class="model-registry-list__toolbar mb-3">
        <v-text-field
          v-model="search"
          :label="t('training_core.modelRegistry.search')"
          prepend-inner-icon="mdi-magnify"
          variant="outlined"
          density="compact"
          hide-details
          clearable
        />
        <v-menu location="bottom end">
          <template #activator="{ props: menuProps }">
            <v-btn
              v-bind="menuProps"
              icon="mdi-filter-variant"
              variant="outlined"
              size="small"
              :aria-label="t('training_core.modelRegistry.filters.stage')"
              :title="t('training_core.modelRegistry.filters.stage')"
            />
          </template>
          <v-list density="compact" min-width="176">
            <v-list-subheader>{{ t('training_core.modelRegistry.filters.stage') }}</v-list-subheader>
            <v-list-item
              v-for="stage in stageFilters"
              :key="stage"
              :title="stageFilterLabel(stage)"
              :active="stageFilter === stage"
              @click="stageFilter = stage"
            />
          </v-list>
        </v-menu>
      </div>

      <v-alert v-if="loadError" type="error" variant="tonal" density="compact" class="mb-3">
        {{ loadError }}
        <v-btn size="small" variant="text" class="mt-2" :loading="loading" @click="emit('retry')">
          {{ t('training_core.common.actions.retry') }}
        </v-btn>
      </v-alert>

      <template v-if="!loadError">
      <div class="d-none d-lg-block model-registry-list__desktop">
        <v-data-table
          :items="visibleItems"
          :headers="headers"
          :loading="loading"
          item-value="id"
          :items-per-page="20"
          density="compact"
          hover
          class="model-registry-list__table sm-list-table sm-list-table--pinned-actions sm-list-table--page"
        >
          <template #[`item.name`]="{ item }">
            <button
              type="button"
              class="model-registry-list__name text-primary"
              :class="{ 'model-registry-list__name--selected': item.id === selectedId }"
              @click="emit('select', item)"
            >
              {{ item.name }}
            </button>
            <div class="text-caption text-medium-emphasis text-truncate model-registry-list__description">
              {{ visibilityLabel(item.visibility) }}
            </div>
          </template>
          <template #[`item.task`]="{ item }">
            <span class="text-body-2 text-truncate">{{ taskLabel(item) }}</span>
          </template>
          <template #[`item.latest_version_number`]="{ item }">
            <span class="text-medium-emphasis">{{ item.latest_version_number ? `v${item.latest_version_number}` : t('training_core.common.unset') }}</span>
          </template>
          <template #[`item.stage`]="{ item }">
            <div v-if="item.latest_version" class="model-registry-list__stage-cell">
              <v-chip
                class="model-registry-list__stage-chip"
                size="small"
                :color="stageColor(item.latest_version.stage)"
                variant="tonal"
                :title="stageLabel(latestStage(item))"
              >
                {{ stageLabel(latestStage(item)) }}
              </v-chip>
            </div>
            <span v-else class="text-medium-emphasis">{{ t('training_core.common.unset') }}</span>
          </template>
          <template #[`item.source_run`]="{ item }">
            <span class="text-truncate model-registry-list__source-run">{{ sourceRunLabel(item) }}</span>
          </template>
          <template #[`item.metrics`]="{ item }">
            <span class="text-truncate model-registry-list__metrics">{{ metricsLabel(item) }}</span>
          </template>
          <template #[`item.owner`]="{ item }">
            <span class="text-medium-emphasis">{{ ownerLabel(item) }}</span>
          </template>
          <template #[`item.updated_at`]="{ item }">
            <span class="text-medium-emphasis">{{ formatTime(item.updated_at) }}</span>
          </template>
          <template #[`item.actions`]="{ item }">
            <ModelRegistryRowActions :can-admin="canAdmin" :disabled="loading"
              @open="emit('select', item)" @delete="emit('delete', item)" />
          </template>
          <template #no-data>
            <div class="text-center text-medium-emphasis py-8">
              <StateIllustration :name="hasFilters ? 'no-search-results' : 'no-models'" :width="128" />
              {{ hasFilters ? t('training_core.modelRegistry.noSearchResults') : t('training_core.modelRegistry.empty') }}
            </div>
          </template>
        </v-data-table>
      </div>

      <div class="d-lg-none model-registry-list__mobile">
        <v-progress-linear v-if="loading" indeterminate color="primary" class="mb-3" />
        <div v-if="!loading && !visibleItems.length" class="text-center text-medium-emphasis py-6" role="status">
          <StateIllustration :name="hasFilters ? 'no-search-results' : 'no-models'" :width="128" class="mb-2" />
          {{ hasFilters ? t('training_core.modelRegistry.noSearchResults') : t('training_core.modelRegistry.empty') }}
        </div>
        <slot name="mobile-detail" />
        <v-card
          v-for="item in visibleItems.filter(candidate => !(hideSelectedMobile && candidate.id === selectedId))"
          :key="item.id"
          variant="outlined"
          class="model-registry-list__mobile-card mb-3"
          :class="{ 'model-registry-list__mobile-card--selected': item.id === selectedId }"
          @click="emit('select', item)"
        >
          <v-card-text class="d-flex align-start ga-3">
            <v-avatar :color="stageColor(latestStage(item))" variant="tonal" size="56">
              <v-icon icon="mdi-cube-outline" />
            </v-avatar>
            <div class="min-width-0 flex-grow-1">
              <div class="text-subtitle-1 font-weight-medium text-truncate">
                {{ item.name }}<span v-if="item.latest_version_number" class="model-registry-list__mobile-version"> v{{ item.latest_version_number }}</span>
              </div>
              <div class="d-flex flex-wrap align-center ga-2 mt-1">
                <v-chip v-if="item.latest_version" size="small" :color="stageColor(item.latest_version.stage)" variant="tonal">
                  {{ stageLabel(latestStage(item)) }}
                </v-chip>
                <span class="model-registry-list__registered text-caption text-medium-emphasis">{{ t('training_core.modelRegistry.registeredOn') }} {{ formatDate(item.created_at) }}</span>
                <span class="model-registry-list__updated text-caption text-medium-emphasis">{{ t('training_core.modelRegistry.updatedAt') }} {{ formatTime(item.updated_at) }}</span>
              </div>
            </div>
          </v-card-text>
          <div class="model-registry-list__mobile-actions">
            <ModelRegistryRowActions :can-admin="canAdmin" :disabled="loading"
              @open="emit('select', item)" @delete="emit('delete', item)" />
          </div>
        </v-card>
      </div>
      </template>
    </v-card-text>
  </v-card>
</template>

<style scoped>
.model-registry-list {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.model-registry-list__toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
}

.model-registry-list__toolbar .v-input {
  min-width: 0;
  flex: 1 1 auto;
}

.model-registry-list__count {
  flex: 0 0 auto;
}

.model-registry-list__name {
  display: block;
  max-width: 100%;
  border: 0;
  background: transparent;
  cursor: pointer;
  font: inherit;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: left;
  white-space: nowrap;
}

.model-registry-list__name--selected {
  font-weight: 600;
}

.model-registry-list__description {
  max-width: 180px;
}

.model-registry-list__source-run,
.model-registry-list__metrics {
  display: block;
  max-width: 130px;
}

.model-registry-list__table :deep(.v-data-table__th),
.model-registry-list__table :deep(.v-data-table__td) {
  padding: 0 5px;
  white-space: nowrap;
  word-break: keep-all;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: .74rem;
  line-height: 1.25;
}

.model-registry-list__table :deep(table) {
  table-layout: fixed;
  width: 100%;
  min-width: 0;
}

.model-registry-list__table :deep(.v-table__wrapper) {
  overflow-x: auto;
}

.model-registry-list__table :deep(.v-data-table__th:nth-child(1)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(1)) { width: 21%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(2)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(2)) { width: 11%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(3)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(3)) { width: 8%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(4)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(4)) { width: 13%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(5)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(5)) { width: 11%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(6)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(6)) { width: 10%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(7)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(7)) { width: 8%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(8)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(8)) { width: 10%; }
.model-registry-list__table :deep(.v-data-table__th:nth-child(9)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(9)) { width: 104px; min-width: 104px; }

.model-registry-list__table :deep(.v-data-table__th:nth-child(4)),
.model-registry-list__table :deep(.v-data-table__td:nth-child(4)) {
  min-width: 88px;
  width: 88px;
  white-space: nowrap;
}

.model-registry-list__stage-cell {
  display: flex;
  align-items: center;
  min-width: 0;
  overflow: visible;
}

.model-registry-list__stage-chip {
  display: inline-flex;
  flex: 0 0 auto;
  width: max-content;
  min-width: 56px;
  max-width: 100%;
  min-height: 24px;
  justify-content: center;
  padding-inline: 8px;
  font-size: .72rem;
  letter-spacing: 0;
  overflow: visible;
  white-space: nowrap;
  text-transform: none !important;
}

.model-registry-list__stage-chip :deep(.v-chip__content) {
  min-width: 0;
  padding-inline: 0;
  overflow: visible;
  text-overflow: clip;
  white-space: nowrap;
}

.model-registry-list__table :deep(.v-data-table__th) {
  vertical-align: middle;
  white-space: nowrap;
  word-break: keep-all;
  overflow: hidden;
  text-overflow: ellipsis;
}

.model-registry-list__table :deep(.v-data-table__tr) {
  height: 58px;
}

.model-registry-list__mobile-card {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
}

.model-registry-list__mobile-actions {
  padding: 4px 12px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.model-registry-list__mobile-card--selected {
  border: 2px solid rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), .04);
}

.model-registry-list__mobile-detail {
  margin-bottom: 12px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  overflow: hidden;
}

.model-registry-list__registered {
  display: none;
}

.model-registry-list__updated {
  display: inline;
}

@media (min-width: 1280px) {
  .model-registry-list {
    display: flex;
    flex-direction: column;
  }

  .model-registry-list > :deep(.v-card-text) {
    display: flex;
    flex: 1 1 auto;
    flex-direction: column;
    min-height: 0;
  }

  .model-registry-list__desktop {
    display: flex !important;
    flex: 1 1 auto;
    min-height: 0;
    flex-direction: column;
  }

  .model-registry-list__table {
    display: flex;
    flex: 1 1 auto;
    min-height: 0;
    flex-direction: column;
  }

  .model-registry-list__table :deep(.v-table__wrapper) {
    flex: 1 1 auto;
  }
}

.min-width-0 {
  min-width: 0;
}

@media (max-width: 959px) {
  .model-registry-list__mobile-detail {
    margin-bottom: 14px !important;
  }

  .model-registry-list__mobile-card {
    min-height: 104px;
    margin-bottom: 8px !important;
  }

  .model-registry-list__mobile-card > :deep(.v-card-text) {
    box-sizing: border-box;
    padding: 14px 18px !important;
    align-items: center !important;
    gap: 12px !important;
  }

  .model-registry-list__mobile-card > :deep(.v-card-text > .v-avatar) {
    flex: 0 0 56px;
  }

  .model-registry-list__mobile-card .text-subtitle-1 {
    font-size: 1.25rem !important;
    line-height: 28px;
  }

  .model-registry-list__mobile-card .v-chip {
    font-size: .86rem;
  }

  .model-registry-list__mobile-card .v-btn {
    flex: 0 0 auto;
  }

  .model-registry-list__registered {
    display: inline;
  }

  .model-registry-list__updated {
    display: none;
  }
}

@media (max-width: 420px) {
  .model-registry-list__mobile-card {
    min-height: 96px;
  }

  .model-registry-list__mobile-card > :deep(.v-card-text) {
    padding: 12px 14px !important;
    gap: 8px !important;
  }

  .model-registry-list__mobile-card > :deep(.v-card-text > .v-avatar) {
    flex-basis: 48px;
    width: 48px !important;
    height: 48px !important;
  }

  .model-registry-list__mobile-card .text-subtitle-1 {
    font-size: 1.05rem !important;
    line-height: 24px;
  }
}

@media (min-width: 960px) and (max-width: 1279px) {
  .model-registry-list__mobile-card {
    min-height: 104px;
    margin-bottom: 8px !important;
  }

  .model-registry-list__mobile-card > :deep(.v-card-text) {
    box-sizing: border-box;
    padding: 12px 10px !important;
    gap: 10px !important;
  }

  .model-registry-list__mobile-card > :deep(.v-card-text > .v-avatar) {
    display: none;
  }

  .model-registry-list__mobile-card .text-subtitle-1 {
    font-size: 1.1rem !important;
    line-height: 26px;
  }
}
</style>
