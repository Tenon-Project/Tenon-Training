<template>
  <v-container
    fluid
    class="training-envpresets"
    :class="{ 'training-envpresets--embedded': props.embedded }"
  >
    <div class="training-envpresets__content">
    <header v-if="!props.embedded" class="training-envpresets__header">
      <div>
        <nav class="training-envpresets__breadcrumb" :aria-label="t('training_core.envPresetList.breadcrumbAria', '当前位置')">
          <button
            type="button"
            class="training-envpresets__crumb-link"
            @click="router.push('/plugins/training-core/projects')"
          >{{ t('training_core.projectDetail.eyebrow', '训练项目') }}</button>
          <v-icon v-if="projectName" icon="mdi-chevron-right" size="16" />
          <button
            v-if="projectName && projectId"
            type="button"
            class="training-envpresets__crumb-link"
            @click="router.push(`/plugins/training-core/projects/${projectId}`)"
          >{{ projectName }}</button>
          <span v-else-if="projectName">{{ projectName }}</span>
          <v-icon icon="mdi-chevron-right" size="16" />
          <span class="training-envpresets__crumb-current">{{ t('training_core.envPresetList.title', '环境预设') }}</span>
        </nav>
        <h1 class="training-envpresets__title">{{ t('training_core.envPresetList.title', '环境预设') }}</h1>
      </div>
      <div class="training-envpresets__header-actions">
        <v-btn
          class="training-envpresets__refresh"
          color="default"
          variant="text"
          size="small"
          rounded="lg"
          icon="mdi-refresh"
          :loading="loading"
          :disabled="loading"
          :aria-label="t('training_core.envPresetList.actions.refresh', '刷新')"
          data-test="env-preset-refresh"
          @click="load"
        />
        <v-btn
          v-if="canWrite"
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          prepend-icon="mdi-plus"
          :disabled="loading"
          data-test="env-preset-create"
          @click="openCreate"
        >
          {{ t('training_core.envPresetList.actions.create', '新建预设') }}
        </v-btn>
      </div>
    </header>

    <section class="training-envpresets__toolbar mb-3">
      <div class="training-envpresets__toolbar-content">
        <v-text-field
          class="training-envpresets__search-field"
          v-model="searchDraft"
          density="compact"
          variant="outlined"
          clearable
          hide-details
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.envPresetList.filters.searchPlaceholder', '按预设名称搜索')"
          :aria-label="t('training_core.envPresetList.filters.searchLabel', '搜索环境预设')"
          :disabled="loading"
          data-test="env-preset-search"
          @keyup.enter="applySearch"
          @click:clear="clearSearch"
        />
        <v-select
          class="training-envpresets__framework-filter"
          :model-value="frameworkFilter"
          :items="frameworkOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :aria-label="t('training_core.envPresetList.filters.frameworkLabel', '框架')"
          :disabled="loading"
          data-test="env-preset-framework"
          @update:model-value="onFrameworkChange"
        />
        <v-select
          class="training-envpresets__status-filter"
          :model-value="statusFilter"
          :items="statusOptions"
          item-title="title"
          item-value="value"
          density="compact"
          variant="outlined"
          hide-details
          :aria-label="t('training_core.envPresetList.filters.statusLabel', '状态')"
          :disabled="loading"
          data-test="env-preset-status"
          @update:model-value="onStatusChange"
        />
        <v-btn
          class="training-envpresets__reset-filter"
          color="default"
          variant="text"
          size="small"
          rounded="lg"
          :disabled="loading || !hasActiveFilters"
          data-test="env-preset-reset"
          @click="resetFilters"
        >
          {{ t('training_core.envPresetList.actions.resetFilters', '重置') }}
        </v-btn>
        <v-btn
          class="training-envpresets__mobile-filter"
          variant="outlined"
          size="small"
          rounded="lg"
          prepend-icon="mdi-filter-variant"
          :aria-label="t('training_core.envPresetList.actions.openFilters', '打开筛选')"
          data-test="env-preset-mobile-filter"
          @click="mobileFilterOpen = true"
        >
          {{ t('training_core.envPresetList.actions.filter', '筛选') }}
        </v-btn>
        <div class="training-envpresets__embedded-actions">
          <v-btn-toggle
            v-model="viewMode"
            mandatory
            density="compact"
            variant="outlined"
            divided
            class="training-view-toggle d-none d-md-inline-flex"
            :aria-label="t('training_core.common.viewMode.label', '切换视图')"
          >
            <v-btn value="cards" size="small" icon="mdi-view-grid-outline" :title="t('training_core.common.viewMode.cards', '卡片视图')" :aria-label="t('training_core.common.viewMode.cards', '卡片视图')" />
            <v-btn value="table" size="small" icon="mdi-format-list-bulleted" :title="t('training_core.common.viewMode.table', '列表视图（批量操作）')" :aria-label="t('training_core.common.viewMode.table', '列表视图（批量操作）')" />
          </v-btn-toggle>
          <template v-if="props.embedded">
            <v-btn
              class="training-envpresets__refresh"
              color="default"
              variant="text"
              size="small"
              rounded="lg"
              icon="mdi-refresh"
              :loading="loading"
              :disabled="loading"
              :aria-label="t('training_core.envPresetList.actions.refresh', '刷新')"
              :title="t('training_core.envPresetList.actions.refresh', '刷新')"
              data-test="env-preset-refresh"
              @click="load"
            />
            <v-btn
              v-if="canWrite"
              color="primary"
              variant="flat"
              size="small"
              rounded="lg"
              prepend-icon="mdi-plus"
              :disabled="loading"
              data-test="env-preset-create"
              @click="openCreate"
            >
              {{ t('training_core.envPresetList.actions.create', '新建预设') }}
            </v-btn>
          </template>
        </div>
      </div>
    </section>

    <v-alert v-if="selectionUnavailable && !readFailed" type="warning" variant="tonal" density="compact" class="mb-3">{{ t('training_core.envPresetList.errors.linkUnavailable') }}</v-alert>

    <div v-if="hasResults || loading" class="training-envpresets__workspace">
      <section v-if="viewMode === 'cards'" class="training-envpresets__cards-section d-none d-md-block">
        <v-progress-linear v-if="loading" indeterminate height="2" color="primary" class="mb-3" />
        <div class="training-envpresets__card-grid">
          <article
            v-for="item in presets"
            :key="item.id"
            class="training-envpresets__card"
            :class="{ 'training-envpresets__card--selected': detailOpen && selectedPresetId === item.id }"
            @click="selectPreset(item)"
          >
            <div class="training-envpresets__card-head">
              <div class="training-envpresets__card-identity">
                <span class="training-envpresets__name-icon" aria-hidden="true">
                  <v-icon :icon="item.archived ? 'mdi-archive-outline' : item.kind === 'venv' ? 'mdi-language-python' : 'mdi-docker'" size="18" />
                </span>
                <div class="training-envpresets__name-cell">
                  <button type="button" class="training-envpresets__card-title" :title="item.name" @click.stop="selectPreset(item)">{{ item.name }}</button>
                  <span class="training-envpresets__name-kind">{{ kindLabel(item.kind) }}</span>
                </div>
              </div>
              <EnvPresetStatus :preset="item" size="small" />
            </div>

            <div class="training-envpresets__card-specs">
              <span v-if="specText(item.latest_framework) !== emptyText" class="training-envpresets__spec-pill">
                {{ formatFramework(item.latest_framework, t) }}
              </span>
              <span v-if="specText(item.latest_cuda_version) !== emptyText" class="training-envpresets__spec-pill training-envpresets__mono">
                CUDA {{ specText(item.latest_cuda_version) }}
              </span>
              <span v-if="specText(item.latest_python_version) !== emptyText" class="training-envpresets__spec-pill training-envpresets__mono">
                Python {{ specText(item.latest_python_version) }}
              </span>
              <span v-if="item.latest_version" class="training-envpresets__version-tag training-envpresets__mono">
                {{ latestVersionLabel(item.latest_version) }}
              </span>
              <span v-if="imageSourceLabel(item.latest_image_source_type) !== emptyText" class="training-envpresets__spec-pill">
                {{ imageSourceLabel(item.latest_image_source_type) }}
              </span>
            </div>

            <footer class="training-envpresets__card-footer" @click.stop>
              <div class="training-envpresets__card-meta">
                <span>{{ t('training_core.envPresetList.references', '{count} 个引用', { count: jobCount(item) }) }}</span>
                <span aria-hidden="true">·</span>
                <span class="training-envpresets__time">{{ formatTime(item.latest_version_at || item.created_at) }}</span>
              </div>
              <EnvPresetRowActions :show-details="false" :can-write="canWrite" :can-delete="canDelete" :busy="Boolean(deletingPresetId) || batchDeleting || loading"
                :expanded="isDetailSheet && detailOpen && selectedPresetId === item.id"
                @details="selectPreset(item)" @delete="onDeletePreset(item)" @new-version="openNewVersion(item)" />
            </footer>
          </article>
        </div>
        <div v-if="maxPage > 1" class="training-envpresets__cards-pagination">
          <span class="text-caption text-medium-emphasis">
            {{ t('training_core.envPresetList.pagination.pageSummary', '第 {page} / {maxPage} 页', { page, maxPage }) }}
          </span>
          <v-pagination
            :model-value="page"
            :length="maxPage"
            density="compact"
            :disabled="loading"
            :aria-label="t('training_core.envPresetList.pagination.aria', '环境预设分页')"
            @update:model-value="onPageChange"
          />
        </div>
      </section>

      <section class="training-envpresets__main-surface" :class="{ 'd-md-none': viewMode === 'cards' }">
        <v-card variant="outlined" class="training-envpresets__list-card sm-list-table--page-frame">
          <v-progress-linear v-if="loading" indeterminate height="2" color="primary" />
          <div v-if="canDelete && selectedIds.length > 0" class="training-batch-bar">
            <span class="training-batch-bar__count">{{ t('training_core.common.batch.selected', '已选 {count} 项', { count: selectedIds.length }) }}</span>
            <div class="training-batch-bar__actions">
              <v-btn
                size="small"
                color="error"
                variant="tonal"
                rounded="lg"
                prepend-icon="mdi-delete-outline"
                :loading="batchDeleting"
                :disabled="loading || Boolean(deletingPresetId)"
                @click="onBatchDeletePresets"
              >
                {{ t('training_core.common.batch.delete', '批量删除') }}
              </v-btn>
              <v-btn size="small" variant="text" rounded="lg" :disabled="batchDeleting" @click="selectedIds = []">
                {{ t('training_core.common.batch.clear', '取消选择') }}
              </v-btn>
            </div>
          </div>
          <div class="training-envpresets__table-list sm-page-table__body">
            <v-table density="compact" class="training-envpresets__table sm-list-table" :style="{ '--preset-actions-width': `${56 + (canDelete ? 48 : 0) + (canWrite ? 48 : 0)}px` }">
              <thead>
                <tr>
                  <th v-if="canDelete" class="training-envpresets__select-col">
                    <v-checkbox-btn
                      :model-value="allSelected"
                      :indeterminate="someSelected"
                      density="compact"
                      :aria-label="t('training_core.common.batch.selectAll', '全选')"
                      @update:model-value="toggleSelectAll"
                    />
                  </th>
                  <th>
                    <span v-if="!isDetailSheet" class="training-envpresets__table-label--desktop">{{ t('training_core.envPresetList.headers.name', '名称') }}</span>
                    <span v-else class="training-envpresets__table-label--compact">{{ t('training_core.envPresetList.headers.presetName', '预设名称') }}</span>
                  </th>
                  <th>{{ t('training_core.envPresetList.headers.framework', '框架') }}</th>
                  <th>{{ t('training_core.envPresetList.headers.cuda', 'CUDA') }}</th>
                  <th>{{ t('training_core.envPresetList.headers.python', 'Python') }}</th>
                  <th>
                    <span v-if="!isDetailSheet" class="training-envpresets__table-label--desktop">{{ t('training_core.envPresetList.headers.imageSource', '镜像来源') }}</span>
                    <span v-else class="training-envpresets__table-label--compact">{{ t('training_core.envPresetList.headers.imageSourceReadable', '镜像来源（可读）') }}</span>
                  </th>
                  <th>
                    <span v-if="!isDetailSheet" class="training-envpresets__table-label--desktop">{{ t('training_core.envPresetList.headers.latestVersion', '最新版本') }}</span>
                    <span v-else class="training-envpresets__table-label--compact">{{ t('training_core.envPresetList.headers.versionCount', '版本数') }}</span>
                  </th>
                  <th>{{ t('training_core.envPresetList.headers.jobCount', '引用任务') }}</th>
                  <th>{{ t('training_core.envPresetList.headers.status', '状态') }}</th>
                  <th>{{ t('training_core.envPresetList.headers.updatedAt', '更新时间') }}</th>
                  <th class="text-end">{{ t('training_core.envPresetList.headers.actions', '操作') }}</th>
                </tr>
              </thead>
              <tbody>
                <template v-for="item in presets" :key="item.id">
                  <tr
                    class="training-envpresets__row"
                    :class="{ 'training-envpresets__row--selected': detailOpen && selectedPresetId === item.id }"
                    :aria-selected="detailOpen && selectedPresetId === item.id"
                    @click="selectPreset(item)"
                  >
                    <td v-if="canDelete" class="training-envpresets__select-col" @click.stop>
                      <v-checkbox-btn
                        :model-value="selectedIds.includes(item.id)"
                        density="compact"
                        :aria-label="item.name"
                        @update:model-value="toggleSelectOne(item.id)"
                      />
                    </td>
                    <td>
                      <button type="button" class="training-envpresets__name-button" @click.stop="selectPreset(item)">
                        <span class="training-envpresets__name-icon" aria-hidden="true">
                          <v-icon :icon="item.archived ? 'mdi-archive-outline' : item.kind === 'venv' ? 'mdi-language-python' : 'mdi-docker'" size="16" />
                        </span>
                        <span class="training-envpresets__name-cell">
                          <span class="training-envpresets__name-text" :title="item.name">{{ item.name }}</span>
                          <span class="training-envpresets__name-kind">{{ kindLabel(item.kind) }}</span>
                        </span>
                      </button>
                    </td>
                    <td class="text-medium-emphasis">{{ formatFramework(item.latest_framework, t) }}</td>
                    <td class="training-envpresets__mono text-medium-emphasis">{{ specText(item.latest_cuda_version) }}</td>
                    <td class="training-envpresets__mono text-medium-emphasis">{{ specText(item.latest_python_version) }}</td>
                    <td class="text-medium-emphasis">{{ imageSourceLabel(item.latest_image_source_type) }}</td>
                    <td class="training-envpresets__mono">
                      <span v-if="!isDetailSheet" class="training-envpresets__table-value--desktop training-envpresets__version-tag">{{ latestVersionLabel(item.latest_version) }}</span>
                      <span v-else class="training-envpresets__table-value--compact">{{ versionCount(item) }}</span>
                    </td>
                    <td class="training-envpresets__mono text-medium-emphasis">{{ jobCount(item) }}</td>
                    <td>
                      <EnvPresetStatus :preset="item" size="small" />
                    </td>
                    <td class="text-medium-emphasis">
                      <span class="training-envpresets__time">{{ formatTime(item.latest_version_at || item.created_at) }}</span>
                    </td>
                    <td class="text-end" @click.stop>
                      <EnvPresetRowActions :can-write="canWrite" :can-delete="canDelete" :busy="Boolean(deletingPresetId) || batchDeleting || loading"
                        :expanded="isDetailSheet && detailOpen && selectedPresetId === item.id"
                        @details="selectPreset(item)" @delete="onDeletePreset(item)" @new-version="openNewVersion(item)" />
                    </td>
                  </tr>
                </template>
              </tbody>
            </v-table>
          </div>

          <div class="training-envpresets__mobile-list sm-page-table__body">
            <article
              v-for="item in presets"
              :key="item.id"
              class="training-envpresets__mobile-card"
              :class="{ 'training-envpresets__mobile-card--selected': detailOpen && selectedPresetId === item.id }"
            >
              <div class="training-envpresets__mobile-card-header">
                <button
                  type="button"
                  class="training-envpresets__mobile-item"
                  :class="{ 'training-envpresets__mobile-item--selected': detailOpen && selectedPresetId === item.id }"
                  :aria-expanded="detailOpen && selectedPresetId === item.id"
                  :aria-pressed="detailOpen && selectedPresetId === item.id"
                  @click="selectPreset(item)"
                >
                  <v-icon :icon="item.archived ? 'mdi-archive-outline' : 'mdi-package-variant'" />
                  <span class="training-envpresets__mobile-item-main">
                    <span class="training-envpresets__mobile-item-title">
                      <strong>{{ item.name }}</strong>
                      <v-chip
                        v-if="item.latest_version"
                        size="x-small"
                        variant="tonal"
                        color="primary"
                        class="training-envpresets__mobile-version-chip"
                      >
                        {{ latestVersionLabel(item.latest_version) }}
                      </v-chip>
                    </span>
                    <small>{{ mobileMeta(item) }}</small>
                  </span>
                </button>
                <div class="training-envpresets__mobile-trailing">
                  <EnvPresetStatus :preset="item" size="small" />

                </div>
                <div class="training-envpresets__mobile-actions">
                  <EnvPresetRowActions :show-details="false" :can-write="canWrite" :can-delete="canDelete" :busy="Boolean(deletingPresetId) || loading"
                        :expanded="isDetailSheet && detailOpen && selectedPresetId === item.id"
                        @details="selectPreset(item)" @delete="onDeletePreset(item)" @new-version="openNewVersion(item)" />
                </div>
              </div>

            </article>
          </div>

          <v-card-actions v-if="maxPage > 1" class="training-envpresets__pagination">
            <span class="text-caption text-medium-emphasis">
              {{ t('training_core.envPresetList.pagination.pageSummary', '第 {page} / {maxPage} 页', { page, maxPage }) }}
            </span>
            <v-spacer />
            <v-pagination
              :model-value="page"
              :length="maxPage"
              density="comfortable"
              :disabled="loading"
              :aria-label="t('training_core.envPresetList.pagination.aria', '环境预设分页')"
              @update:model-value="onPageChange"
            />
          </v-card-actions>
        </v-card>
      </section>

    </div>

    <TrainingLoadState
      v-else-if="readFailed || loadError"
      surface
      :title="loadError || t('training_core.envPresetList.errors.load', '环境预设加载失败，请稍后重试。')"
      :loading="loading"
      @retry="load()"
    />
    <section v-else class="training-envpresets__empty" aria-live="polite">
      <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-env-presets'" />
      <h3 class="text-h6 mt-2">{{ emptyTitle }}</h3>
      <p class="text-body-2 text-medium-emphasis">{{ emptyDescription }}</p>
      <div class="d-flex flex-wrap justify-center ga-2 mt-3">
        <v-btn
          v-if="hasActiveFilters"
          variant="outlined"
          @click="resetFilters"
        >
          {{ t('training_core.envPresetList.actions.resetFilters', '重置') }}
        </v-btn>
        <v-btn v-if="canWrite && !hasActiveFilters" color="primary" prepend-icon="mdi-plus" @click="openCreate">
          {{ t('training_core.envPresetList.actions.create', '新建预设') }}
        </v-btn>
      </div>
    </section>
    </div>

    <v-navigation-drawer
      v-if="props.active && detailOpen && !isDetailSheet && hasResults && Boolean(selectedPreset)"
      v-model="detailOpen"
      location="right"
      temporary
      :scrim="false"
      disable-route-watcher
      width="432"
      class="training-envpresets__detail-drawer"
      :aria-label="t('training_core.envPresetVersions.aria.label', '环境预设版本详情')"
      data-test="env-preset-detail-drawer"
      @update:model-value="onDesktopDetailVisibilityChanged"
    >
      <EnvPresetDetailPanel
        v-if="selectedPreset"
        :preset="selectedPreset"
        :project-id="projectId"
        :can-write="canWrite"
        :can-delete="canDelete"
        :refresh-key="versionsRefreshKey"
        :referenced-job-count="jobCount(selectedPreset)"
        @new-version="openNewVersion"
        @copy-version="openCopyVersion"
        @changed="onVersionsChanged"
        @close="closeDetail"
      />
    </v-navigation-drawer>

    <v-bottom-sheet v-if="props.active && detailOpen && isDetailSheet && hasResults && selectedPreset" :model-value="detailOpen" :close-on-back="false" class="sm-bottom-sheet" @update:model-value="onDesktopDetailVisibilityChanged">
      <div class="sm-bottom-sheet__surface">
        <EnvPresetDetailPanel :preset="selectedPreset" :project-id="projectId" :can-write="canWrite" :can-delete="canDelete"
          :refresh-key="versionsRefreshKey" :referenced-job-count="jobCount(selectedPreset)" mobile
          @new-version="openNewVersion" @copy-version="openCopyVersion" @changed="onVersionsChanged" @close="closeDetail" />
      </div>
    </v-bottom-sheet>

    <EnvPresetEditDialog
      v-if="canWrite && props.active"
      v-model="editDialog.show"
      :mode="editDialog.mode"
      :preset="editDialog.preset"
      :initial-spec="editDialog.initialSpec"
      :project-id="projectId"
      @open-container-image-build="openContainerImageBuild"
      @saved="onSaved"
    />

    <v-dialog v-model="mobileFilterOpen" max-width="420" scrollable>
      <v-card class="training-envpresets__mobile-filter-dialog">
        <v-card-title class="d-flex align-center justify-space-between">
          <span>{{ t('training_core.envPresetList.filters.mobileTitle', '筛选环境预设') }}</span>
          <v-btn
            icon="mdi-close"
            size="small"
            variant="text"
            :aria-label="t('training_core.common.actions.close', '关闭')"
            :title="t('training_core.common.actions.close', '关闭')"
            @click="mobileFilterOpen = false"
          />
        </v-card-title>
        <v-card-text class="training-envpresets__mobile-filter-dialog-body">
          <v-select
            :model-value="frameworkFilter"
            :items="frameworkOptions"
            item-title="title"
            item-value="value"
            density="comfortable"
            variant="outlined"
            :label="t('training_core.envPresetList.filters.frameworkLabel', '框架')"
            @update:model-value="onFrameworkChange"
          />
          <v-select
            :model-value="statusFilter"
            :items="statusOptions"
            item-title="title"
            item-value="value"
            density="comfortable"
            variant="outlined"
            :label="t('training_core.envPresetList.filters.statusLabel', '状态')"
            @update:model-value="onStatusChange"
          />
        </v-card-text>
        <v-card-actions>
          <v-btn variant="text" :disabled="!hasActiveFilters" @click="resetFilters">
            {{ t('training_core.envPresetList.actions.resetFilters', '重置') }}
          </v-btn>
          <v-spacer />
          <v-btn color="primary" variant="flat" @click="mobileFilterOpen = false">
            {{ t('training_core.common.actions.done', '完成') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatFramework } from './composables/useFormatting.ts'
import EnvPresetEditDialog from './components/EnvPresetEditDialog.vue'
import EnvPresetDetailPanel from './components/EnvPresetDetailPanel.vue'
import EnvPresetStatus from './components/EnvPresetStatus.vue'
import EnvPresetRowActions from './components/EnvPresetRowActions.vue'
import TrainingLoadState from './components/TrainingLoadState.vue'
import { useEnvPresetDelete } from './composables/useEnvPresetDelete.ts'
import { useEnvPresetCatalog } from './composables/useEnvPresetCatalog.ts'
import { useTrainingViewMode } from './composables/useTrainingViewMode.ts'
import { useDeleteApproval } from './composables/useDeleteApproval.ts'
import { sameUuid } from './utils/uuid.ts'
import { queryPage, useEnvPresetNavigation } from './composables/useEnvPresetNavigation.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import type { EnvPresetListItem, EnvPresetRuntimeStatus } from './types/envPresetList.ts'
import { trainingRouteParam } from './utils/routeParams.ts'

type EnvPresetDialogMode = 'create' | 'new-version'
type EnvPresetStatusFilter = 'all' | EnvPresetRuntimeStatus

interface EnvPresetSummary {
  id: string
  project_id?: string
  name?: string
  archived?: boolean
  kind?: string | null
}

interface EnvPresetDialogState {
  show: boolean
  mode: EnvPresetDialogMode
  preset: EnvPresetSummary | null
  initialSpec: Record<string, unknown> | null
}

interface CopyVersionPayload {
  preset: EnvPresetSummary
  spec: Record<string, unknown>
}

interface LatestVersionResponse {
  list?: Array<{
    kind?: string | null
    spec_json?: Record<string, unknown> | null
  }>
}

interface SelectOption {
  title: string
  value: EnvPresetStatusFilter
}

interface FrameworkOption {
  title: string
  value: string
}

const props = withDefaults(defineProps<{ active?: boolean; embedded?: boolean }>(), { active: true, embedded: false })

const route = useRoute()
const router = useRouter()
const { showSuccess, showInfo, showWarning, showError, confirm, hasPermission, apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const emptyText = '-'
const pageSize = 20

const page = ref(queryPage(route.query.presetPage))
const selectionUnavailable = ref(false)

const selectedPresetId = ref('')
const detailOpen = ref(false)
const viewMode = useTrainingViewMode('env-presets', 'cards')
const selectedIds = ref<string[]>([])
const batchDeleting = ref(false)
const batchApproval = useDeleteApproval()
let batchDestroyed = false
let batchGeneration = 0

const versionsRefreshKey = ref(0)
const detailSheetBreakpoint = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(max-width: 1023px)')
  : null
const mobileBreakpoint = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(max-width: 599px)')
  : null
const isMobile = ref(mobileBreakpoint?.matches ?? false)
const isDetailSheet = ref(detailSheetBreakpoint?.matches ?? false)
const searchDraft = ref('')
const search = ref('')
const frameworkFilter = ref('')
const statusFilter = ref<EnvPresetStatusFilter>('all')
const mobileFilterOpen = ref(false)
const openingVersionPresetId = ref('')

const editDialog = ref<EnvPresetDialogState>({
  show: false,
  mode: 'create',
  preset: null,
  initialSpec: null,
})

const projectId = computed(() => trainingRouteParam(route, 'projectId'))
const { presets, loading, loadError, readFailed, projectName, maxPage, load, readGeneration } = useEnvPresetCatalog({ projectId, page, pageSize, search, framework: frameworkFilter, status: statusFilter, selectedId: selectedPresetId, detailOpen, autoOpen: () => false })
const presetNavigation = useEnvPresetNavigation({ items: presets, projectId, page,
  ready: computed(() => !loading.value && !readFailed.value && readGeneration() > 0),
  selectedId: selectedPresetId, open: detailOpen, unavailable: selectionUnavailable })
const canWrite = computed(() => hasPermission('plugin.training-core.env.write'))
const canDelete = computed(() => hasPermission('plugin.training-core.project.admin'))
const { deletingPresetId, onDeletePreset } = useEnvPresetDelete({ projectId, presets, canDelete, loading, readGeneration, reload: loadAfterDelete })
const allSelected = computed(() => presets.value.length > 0 && presets.value.every(item => selectedIds.value.includes(item.id)))
const someSelected = computed(() => selectedIds.value.length > 0 && !allSelected.value)
watch([presets, viewMode, canDelete, () => props.active], () => { batchGeneration++; selectedIds.value = [] }, { flush: 'sync' })

function toggleSelectAll(checked: boolean): void {
  selectedIds.value = checked ? presets.value.map(item => item.id) : []
}

function toggleSelectOne(id: string): void {
  if (selectedIds.value.includes(id)) {
    selectedIds.value = selectedIds.value.filter(item => item !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

async function onBatchDeletePresets(): Promise<void> {
  const pid = projectId.value
  if (batchDestroyed || !props.active || !pid || !canDelete.value || loading.value || batchDeleting.value || deletingPresetId.value || !selectedIds.value.length) return
  const ids = [...new Set(selectedIds.value)]
  const targets = ids.map(id => presets.value.find(item => item.id === id && sameUuid(item.project_id, pid)))
  if (targets.some(item => !item)) return
  const generation = readGeneration()
  const intent = ++batchGeneration
  const current = () => intent === batchGeneration && !batchDestroyed && props.active && canDelete.value && !loading.value
    && sameUuid(projectId.value, pid) && generation === readGeneration()
  const selected = (id: string) => selectedIds.value.includes(id)
    && presets.value.some(item => item.id === id && sameUuid(item.project_id, pid))
  batchDeleting.value = true
  let deletedCount = 0
  let pendingCount = 0
  let failedCount = 0
  try {
    if (!await confirm(
      t('training_core.common.confirmAction', '确认操作'),
      t('training_core.envPresetList.confirm.batchDelete', '确定批量删除选中的 {count} 个环境预设？需要审批时将逐条提交。', { count: ids.length }),
    ) || !current() || !ids.every(selected)) return
    for (const id of ids) {
      if (!current() || !selected(id)) break
      try {
        const resp = await apiCall<{ deleted?: boolean; state?: string; approval_id?: string; preset_id?: string }>(
          client => client.post(trainingEndpoints.envPresets.delete(id), batchApproval.payload(id)), { silent: true })
        if (!current()) break
        if (resp?.deleted === true && resp.state === 'deleted' && sameUuid(String(resp.preset_id || ''), id)) {
          deletedCount++
          continue
        }
        if (resp?.state === 'pending_approval' && resp.approval_id) {
          pendingCount++
          await batchApproval.completed(id, resp, current)
          // A pending approval is not a deletion receipt. Leave remaining targets untouched.
          break
        }
        failedCount++
        break
      } catch {
        if (current()) failedCount++
        break
      }
    }
    if (!current()) return
    if (deletedCount) showSuccess(t('training_core.envPresetList.messages.batchDeleted', '已删除 {count} 个环境预设', { count: deletedCount }))
    if (pendingCount) showInfo(t('training_core.envPresetList.messages.batchPending', '{count} 个环境预设删除申请已提交，等待结果确认。', { count: pendingCount }))
    if (failedCount) showError(t('training_core.envPresetList.messages.batchDeleteFailed', '{count} 个环境预设删除失败', { count: failedCount }))
    selectedIds.value = []
    if (deletedCount || pendingCount || failedCount) await load()
  } finally {
    batchDeleting.value = false
  }
}
const selectedPreset = computed(() => (
  presets.value.find((item) => item.id === selectedPresetId.value) ?? null
))
const hasResults = computed(() => presets.value.length > 0)
const hasActiveFilters = computed(() => Boolean(
  search.value || frameworkFilter.value || statusFilter.value !== 'all',
))
const frameworkOptions = computed<FrameworkOption[]>(() => [
  { value: '', title: t('training_core.envPresetList.filters.frameworkAll', '全部框架') },
  ...Array.from(new Set(
    presets.value
      .map((item) => item.latest_framework?.trim() || '')
      .filter(Boolean),
  )).sort((left, right) => left.localeCompare(right)).map((value) => ({
    value,
    title: formatFramework(value, t),
  })),
])
const statusOptions = computed<SelectOption[]>(() => [
  { value: 'all', title: t('training_core.envPresetList.filters.status.all', '全部状态') },
  { value: 'available', title: t('training_core.envPresetList.filters.status.available', '可用') },
  { value: 'building', title: t('training_core.envPresetList.filters.status.building', '构建中') },
  { value: 'failed', title: t('training_core.envPresetList.filters.status.failed', '构建失败') },
  { value: 'not_built', title: t('training_core.envPresetList.filters.status.notBuilt', '未构建') },
  { value: 'archived', title: t('training_core.envPresetList.filters.status.archived', '已归档') },
])
const emptyTitle = computed(() => hasActiveFilters.value
  ? t('training_core.envPresetList.empty.filteredTitle', '没有匹配的环境预设')
  : t('training_core.envPresetList.empty.title', '还没有环境预设'))
const emptyDescription = computed(() => hasActiveFilters.value
  ? t('training_core.envPresetList.empty.filteredDescription', '请调整搜索条件或重置筛选。')
  : t('training_core.envPresetList.empty.description', '环境预设描述训练所需的运行环境（Docker 镜像或 venv 包列表）。'))

function selectPreset(item: EnvPresetListItem): void {
  if (loading.value || !presets.value.some(preset => preset.id === item.id && preset.project_id === projectId.value)) return
  if (isDetailSheet.value && detailOpen.value && selectedPresetId.value === item.id) {
    closeDetail()
    return
  }
  void presetNavigation.select(item)
}

function closeDetail(): void {
  void presetNavigation.close()
}

function onDesktopDetailVisibilityChanged(isOpen: boolean): void {
  if (!isOpen) closeDetail()
}

function onMobileBreakpointChange(event: MediaQueryListEvent): void {
  isMobile.value = event.matches
}

function onDetailSheetBreakpointChange(event: MediaQueryListEvent): void {
  isDetailSheet.value = event.matches
}

function applySearch(): void {
  const nextSearch = searchDraft.value.trim()
  if (nextSearch === search.value && page.value === 1) return
  search.value = nextSearch
  page.value = 1
  void load()
}

function clearSearch(): void {
  searchDraft.value = ''
  if (!search.value) return
  search.value = ''
  page.value = 1
  void load()
}

function onStatusChange(value: unknown): void {
  if (value !== 'all' && value !== 'available' && value !== 'building' && value !== 'failed' && value !== 'not_built' && value !== 'archived') return
  if (value === statusFilter.value) return
  statusFilter.value = value
  page.value = 1
  void load()
}

function onFrameworkChange(value: unknown): void {
  if (typeof value !== 'string' || value === frameworkFilter.value) return
  frameworkFilter.value = value
  page.value = 1
  void load()
}

function onPageChange(value: unknown): void {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 1 || value === page.value) return
  page.value = value
  void load()
}

function resetFilters(): void {
  if (!hasActiveFilters.value) return
  searchDraft.value = ''
  search.value = ''
  frameworkFilter.value = ''
  statusFilter.value = 'all'
  page.value = 1
  void load()
}

function openCreate(): void {
  if (!canWrite.value || loading.value) return
  editDialog.value = { show: true, mode: 'create', preset: null, initialSpec: null }
}

/** 打开新版本对话框，并自动带入最新版本的完整配置。 */
async function openNewVersion(item: EnvPresetSummary): Promise<void> {
  if (!canWrite.value || loading.value || openingVersionPresetId.value) return
  if (!presets.value.some(preset => preset.id === item.id && preset.project_id === projectId.value)) return
  const scopeProject = projectId.value
  openingVersionPresetId.value = String(item.id)
  try {
    const response = await apiCall<LatestVersionResponse>(client => client.get<LatestVersionResponse>(
      trainingEndpoints.projects.envPresetVersions(scopeProject, String(item.id)),
      { params: { page: 1, pageSize: 1 }, suppressErrorToast: true },
    ), { silent: true })
    if (projectId.value !== scopeProject || !presets.value.some(preset => preset.id === item.id)) return
    const latest = Array.isArray(response?.list) ? response.list[0] : undefined
    const initialSpec = latest?.spec_json && typeof latest.spec_json === 'object' && !Array.isArray(latest.spec_json)
      ? latest.spec_json
      : null
    const latestKind = typeof latest?.kind === 'string' ? latest.kind : null
    const presetSummary: EnvPresetSummary = latestKind
      ? { ...item, kind: latestKind }
      : { ...item }
    editDialog.value = {
      show: true,
      mode: 'new-version',
      preset: presetSummary,
      initialSpec,
    }
  } catch {
    if (projectId.value === scopeProject) {
      editDialog.value = { show: true, mode: 'new-version', preset: item, initialSpec: null }
      showWarning(t('training_core.envPresetList.errors.prefillFailed', '无法读取最新版本配置，请刷新后重试'))
    }
  } finally {
    if (openingVersionPresetId.value === String(item.id)) openingVersionPresetId.value = ''
  }
}

function openCopyVersion(payload: CopyVersionPayload): void {
  if (!canWrite.value || loading.value || !presets.value.some(preset => preset.id === payload.preset.id && preset.project_id === projectId.value)) return
  editDialog.value = {
    show: true,
    mode: 'new-version',
    preset: payload.preset,
    initialSpec: payload.spec,
  }
}

function onSaved(result: { state?: string; id?: string | number } | null): void {
  if (result?.state === 'pending_approval') {
    showInfo(t('training_core.jobStates.pendingApproval', '等待审批'))
    editDialog.value.show = false
    return
  }
  if (!result?.id || (result.state && result.state !== 'created')) {
    showWarning(result?.state === 'pending_approval_unavailable'
      ? t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用')
      : t('training_core.envSaveIncomplete', '环境预设未保存'))
    return
  }
  showSuccess(t('training_core.envPresetList.messages.saved', '环境预设已保存'))
  editDialog.value.show = false
  versionsRefreshKey.value += 1
  page.value = 1
  void load()
}

function onVersionsChanged(): void {
  void load()
}

function openContainerImageBuild(): void {
  if (!canWrite.value) return
  void router.push({ name: 'containerImages', query: { action: 'build' } })
}

async function loadAfterDelete(deletedId: string): Promise<void> {
  if (selectedPresetId.value === deletedId) {
    selectedPresetId.value = ''
    detailOpen.value = false
  }
  await load()
}

function formatTime(value: string | null | undefined): string {
  if (!value) return emptyText
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function kindLabel(kind: string | null | undefined): string {
  if (kind === 'docker') return t('training_core.envPresetList.kind.docker', 'Docker 镜像')
  if (kind === 'venv') return t('training_core.envPresetList.kind.venv', 'Python venv')
  return emptyText
}

function latestVersionLabel(version: number | null | undefined): string {
  return version ? `v${version}` : emptyText
}

function versionCount(item: EnvPresetListItem): number {
  const value = Number(item.version_count ?? 0)
  return Number.isFinite(value) && value > 0 ? Math.trunc(value) : 0
}

function imageSourceLabel(sourceType: string | null | undefined): string {
  const keyBySource: Record<string, string> = {
    manual: 'manual',
    public_pull: 'publicPull',
    docker_push: 'dockerPush',
    docker_build: 'dockerBuild',
  }
  const key = sourceType ? keyBySource[sourceType] : undefined
  return key
    ? t(`training_core.envPresetList.imageSources.${key}`, sourceType || emptyText)
    : emptyText
}

function specText(value: string | null | undefined): string {
  const text = typeof value === 'string' ? value.trim() : ''
  return text || emptyText
}

function jobCount(item: EnvPresetListItem): number {
  const value = Number(item.job_count ?? 0)
  return Number.isFinite(value) && value > 0 ? Math.trunc(value) : 0
}

function mobileMeta(item: EnvPresetListItem): string {
  const parts = [specText(item.latest_framework) !== emptyText
    ? formatFramework(item.latest_framework, t)
    : kindLabel(item.kind)]
  const python = specText(item.latest_python_version)
  if (python !== emptyText) {
    parts.push(`${t('training_core.envPresetList.headers.python', 'Python')} ${python}`)
  }
  parts.push(t('training_core.envPresetList.references', '{count} 个引用', { count: jobCount(item) }))
  parts.push(formatTime(item.latest_version_at || item.created_at))
  return parts.join(' · ')
}

watch(() => props.active, active => {
  if (!active) { detailOpen.value = false; editDialog.value.show = false; mobileFilterOpen.value = false }
})

onMounted(() => {
  detailSheetBreakpoint?.addEventListener('change', onDetailSheetBreakpointChange)
  mobileBreakpoint?.addEventListener('change', onMobileBreakpointChange)
  void load()

})
onBeforeUnmount(() => {
  batchDestroyed = true
  detailSheetBreakpoint?.removeEventListener('change', onDetailSheetBreakpointChange)
  mobileBreakpoint?.removeEventListener('change', onMobileBreakpointChange)
})
watch(projectId, (nextProjectId, previousProjectId) => {
  if (!nextProjectId || nextProjectId === previousProjectId) return
  page.value = 1
  selectedPresetId.value = ''
  detailOpen.value = false
  projectName.value = ''
  editDialog.value = { show: false, mode: 'create', preset: null, initialSpec: null }
  searchDraft.value = ''
  search.value = ''
  frameworkFilter.value = ''
  statusFilter.value = 'all'
  void load()
})
defineExpose({ refresh: async () => { await load(); if (detailOpen.value) versionsRefreshKey.value++ } })
</script>

<style scoped>
.training-envpresets {
  min-height: 0;
  margin: 0;
  padding: 0;
  background: transparent;
}

.training-envpresets .v-card {
  background: rgb(var(--v-theme-surface));
}

.training-envpresets__content {
  container-type: inline-size;
  container-name: env-presets;
}

.training-envpresets__header,
.training-envpresets__header-actions,
.training-envpresets__toolbar-content,
.training-envpresets__pagination,
.training-envpresets__mobile-item {
  display: flex;
  align-items: center;
}

.training-envpresets__mobile-item-title {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}

.training-envpresets__mobile-item-title strong {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-envpresets__mobile-version-chip {
  flex: 0 0 auto;
}

.training-envpresets__header {
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 16px;
  margin-bottom: 18px;
}

.training-envpresets__breadcrumb {
  display: flex;
  align-items: center;
  min-width: 0;
  margin: 0 0 14px;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 13px;
  gap: 6px;
}

.training-envpresets__breadcrumb span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-envpresets :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-envpresets__refresh {
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}

.training-envpresets__refresh:hover {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.training-envpresets__crumb-link {
  border: 0;
  padding: 2px 5px;
  margin: -2px -5px;
  border-radius: 5px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.64);
  font: inherit;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-envpresets__crumb-link:hover {
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.training-envpresets__crumb-current {
  color: rgba(var(--v-theme-on-surface), 0.88);
  font-weight: 550;
}

.training-envpresets__breadcrumb span:first-child,
.training-envpresets__breadcrumb span:last-child {
  flex: 0 0 auto;
}

.training-envpresets__title {
  margin: 0 0 6px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 24px;
  font-weight: 700;
  line-height: 1.25;
}

.training-envpresets__header-actions {
  flex-wrap: wrap;
  gap: 8px;
}

.training-envpresets__toolbar-content {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.training-envpresets__search-field {
  flex: 1 1 220px;
  max-width: 340px;
}

.training-envpresets__framework-filter {
  flex: 0 1 156px;
  min-width: 132px;
}

.training-envpresets__status-filter {
  flex: 0 1 140px;
  min-width: 120px;
}

.training-envpresets__embedded-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.training-envpresets__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.training-envpresets__version-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(var(--v-theme-surface-variant), 0.72);
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
}

.training-envpresets__name-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 28px;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
}

.training-envpresets__name-text {
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.training-envpresets__mobile-filter {
  display: none;
}

.training-envpresets__workspace {
  min-width: 0;
}

.training-envpresets__main-surface {
  min-width: 0;
}

.training-envpresets__list-card {
  min-height: 0;
}

.training-envpresets__table-list {
  display: block;
  min-width: 0;
}

.training-envpresets__mobile-list {
  display: none;
}

.training-envpresets__detail-drawer {
  display: block;
  overflow-y: auto;
  background: rgb(var(--v-theme-surface));
}

.training-envpresets__detail-drawer :deep(.env-preset-versions__content) {
  display: block;
}

.training-envpresets__detail-drawer :deep(.env-preset-versions__header) {
  display: none;
}

.training-envpresets__detail-drawer :deep(.env-preset-versions__version-nav) {
  margin-bottom: 18px;
  padding: 0 0 12px;
  border-right: 0;
}

.training-envpresets__detail-drawer :deep(.env-preset-versions__version-button-content) {
  width: 100%;
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
}

.training-envpresets__detail-drawer :deep(.env-preset-versions__detail-grid) {
  grid-template-columns: minmax(0, 1fr);
  gap: 20px;
}

.training-envpresets__detail-drawer :deep(.env-preset-versions__info-block) {
  padding: 0;
  border: 0;
  border-radius: 0;
  background: transparent;
}

.training-envpresets__table :deep(th) {
  white-space: nowrap;
}

.training-envpresets__table-label--compact,
.training-envpresets__table-value--compact {
  display: none;
}

.training-envpresets__table :deep(table) {
  width: 100%;
  table-layout: fixed;
}

.training-envpresets__table :deep(th),
.training-envpresets__table :deep(td) {
  min-width: 0;
  overflow: hidden;
  padding-left: 6px !important;
  padding-right: 6px !important;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-envpresets__table :deep(.v-table__wrapper > table > thead > tr > th),
.training-envpresets__table :deep(.v-table__wrapper > table > tbody > tr > td) {
  padding-left: 6px !important;
  padding-right: 6px !important;
}

.training-envpresets__table :deep(.v-table__wrapper > table > thead > tr > th:first-child),
.training-envpresets__table :deep(.v-table__wrapper > table > tbody > tr > td:first-child) {
  padding-left: 16px !important;
}

.training-envpresets__table :deep(.v-table__wrapper > table > thead > tr > th:last-child),
.training-envpresets__table :deep(.v-table__wrapper > table > tbody > tr > td:last-child) {
  padding-right: 16px !important;
}

.training-envpresets__table :deep(th) {
  font-size: 12px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}

.training-envpresets__table :deep(th:first-child),
.training-envpresets__table :deep(td:first-child) {
  width: 21%;
}

.training-envpresets__table :deep(th:nth-child(2)),
.training-envpresets__table :deep(td:nth-child(2)) {
  width: 11%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(3)),
.training-envpresets__table :deep(td:nth-child(3)) {
  width: 8%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(4)),
.training-envpresets__table :deep(td:nth-child(4)) {
  width: 8%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(5)),
.training-envpresets__table :deep(td:nth-child(5)) {
  width: 13%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(6)),
.training-envpresets__table :deep(td:nth-child(6)) {
  width: 9%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(7)),
.training-envpresets__table :deep(td:nth-child(7)) {
  width: 7%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(8)),
.training-envpresets__table :deep(td:nth-child(8)) {
  width: 9%;
  min-width: 0;
}

.training-envpresets__table :deep(th:nth-child(9)),
.training-envpresets__table :deep(td:nth-child(9)) {
  width: 10%;
  min-width: 0;
}

.training-envpresets__table :deep(th:last-child),
.training-envpresets__table :deep(td:last-child) {
  width: var(--preset-actions-width, 52px);
  min-width: var(--preset-actions-width, 52px);
  padding-inline: 6px;
}

.training-envpresets__time {
  display: inline-block;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  line-height: 1.4;
  white-space: nowrap;
}

.training-envpresets__select-col {
  width: 44px !important;
  min-width: 44px !important;
  padding-inline: 8px !important;
}

.training-envpresets__card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(330px, 1fr));
  gap: 14px;
}

.training-envpresets__card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
  padding: 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 10px);
  background: rgb(var(--v-theme-surface));
  cursor: pointer;
  transition: transform 150ms ease;
}

.training-envpresets__card:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  box-shadow: 0 4px 16px rgba(15, 23, 42, 0.06);
}

.training-envpresets__card--selected {
  border-color: rgb(var(--v-theme-primary));
  box-shadow: 0 0 0 1px rgba(var(--v-theme-primary), 0.28);
}

.training-envpresets__card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.training-envpresets__card-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1 1 auto;
}

.training-envpresets__card-title {
  border: 0;
  padding: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14.5px;
  font-weight: 650;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-envpresets__card-title:hover {
  color: rgb(var(--v-theme-primary));
}

.training-envpresets__card-specs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.training-envpresets__spec-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 6px;
  background: rgba(var(--v-theme-surface-variant), 0.52);
  color: rgba(var(--v-theme-on-surface), 0.8);
  font-size: 12px;
  line-height: 1.4;
}

.training-envpresets__card-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: auto;
  padding-top: 10px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-envpresets__card-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.training-envpresets__cards-pagination {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 14px;
  padding: 0 2px;
}

.training-envpresets__row {
  cursor: pointer;
}

.training-envpresets__row:hover,
.training-envpresets__row--selected {
  background: rgba(var(--v-theme-primary), 0.065);
}

.training-envpresets__row--selected {
  box-shadow: inset 3px 0 0 rgb(var(--v-theme-primary));
}

.training-envpresets__name-button {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: 100%;
  padding: 6px 0;
  border: 0;
  color: inherit;
  background: transparent;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.training-envpresets__name-button span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-envpresets__name-cell {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.training-envpresets__name-kind {
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 12px;
}

.training-envpresets__pagination {
  justify-content: space-between;
  padding: 12px 16px;
}

.training-envpresets__mobile-list {
  display: none;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
}

.training-envpresets__mobile-card {
  position: relative;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.training-envpresets__mobile-card-header {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: stretch;
  min-width: 0;
  gap: 12px;
  padding: 16px;
}

.training-envpresets__mobile-card--selected {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.065);
}

.training-envpresets__mobile-card:has(.training-envpresets__mobile-item:focus-visible) {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.training-envpresets__mobile-item {
  grid-column: 1 / -1;
  flex: 1 1 0;
  width: auto;
  min-width: 0;
  gap: 10px;
  padding: 0;
  border: 0;
  border-radius: 0;
  color: inherit;
  background: transparent;
  text-align: left;
  cursor: pointer;
}

.training-envpresets__mobile-item:focus-visible {
  outline: none;
}

.training-envpresets__mobile-actions {
  grid-column: 2;
  grid-row: 2;
  align-self: center;
}

.training-envpresets__mobile-item--selected {
  background: transparent;
}

.training-envpresets__mobile-trailing {
  display: flex;
  grid-column: 1;
  grid-row: 2;
  align-items: center;
}

.training-envpresets__mobile-item-main {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  gap: 3px;
}

.training-envpresets__mobile-item-main strong,
.training-envpresets__mobile-item-main small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-envpresets__mobile-item-main small {
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  overflow-wrap: anywhere;
  white-space: normal;
  line-height: 1.55;
}

.training-envpresets__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding: 56px 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  text-align: center;
}

.training-envpresets__empty p {
  max-width: 520px;
  margin-bottom: 0;
}

@media (min-width: 1024px) {
  .training-envpresets__toolbar-content {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
  }

  .training-envpresets__toolbar-content > :first-child {
    flex: 1 1 160px;
    min-width: 160px;
  }

  .training-envpresets__toolbar-content > :nth-child(2) {
    flex: 0 1 148px;
    min-width: 132px;
  }

  .training-envpresets__toolbar-content > :nth-child(3),
  .training-envpresets__toolbar-content > :nth-child(4) {
    flex: 0 0 auto;
  }

}

@media (max-width: 959px) {
  .training-envpresets__search-field {
    flex: 1 1 200px;
    max-width: none;
  }

  .training-envpresets__embedded-actions {
    margin-left: auto;
  }
}

@media (max-width: 1023px) {
  .training-envpresets__table-label--desktop,
  .training-envpresets__table-value--desktop {
    display: none;
  }

  .training-envpresets__table-label--compact,
  .training-envpresets__table-value--compact {
    display: inline;
  }

  .training-envpresets__table :deep(th:nth-child(3)),
  .training-envpresets__table :deep(td:nth-child(3)),
  .training-envpresets__table :deep(th:nth-child(7)),
  .training-envpresets__table :deep(td:nth-child(7)) {
    display: none;
  }

  .training-envpresets__table :deep(th:first-child),
  .training-envpresets__table :deep(td:first-child) {
    width: 26%;
  }

  .training-envpresets__table :deep(th:nth-child(2)),
  .training-envpresets__table :deep(td:nth-child(2)) {
    width: 14%;
  }

  .training-envpresets__table :deep(th:nth-child(4)),
  .training-envpresets__table :deep(td:nth-child(4)) {
    width: 13%;
  }

  .training-envpresets__table :deep(th:nth-child(5)),
  .training-envpresets__table :deep(td:nth-child(5)) {
    width: 20%;
  }

  .training-envpresets__table :deep(th:nth-child(6)),
  .training-envpresets__table :deep(td:nth-child(6)) {
    width: 10%;
  }

  .training-envpresets__table :deep(th:nth-child(8)),
  .training-envpresets__table :deep(td:nth-child(8)) {
    width: 11%;
  }

  .training-envpresets__table :deep(th:nth-child(9)),
  .training-envpresets__table :deep(td:nth-child(9)) {
    width: 14%;
  }

  .training-envpresets__table :deep(th:last-child),
  .training-envpresets__table :deep(td:last-child) {
    width: var(--preset-actions-width, 52px);
    min-width: var(--preset-actions-width, 52px);
  }
}

@media (min-width: 600px) and (max-width: 1023px) {
  .training-envpresets__toolbar-content {
    grid-template-columns: minmax(200px, 1fr) minmax(132px, 0.42fr) minmax(124px, 0.36fr);
  }
}

@media (max-width: 1023px) {
  .training-envpresets__toolbar-content > .training-envpresets__reset-filter {
    display: none;
  }
}

@media (max-width: 599px) {

  .training-envpresets__header {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: start;
  }

  .training-envpresets__header > div:first-child {
    display: contents;
  }

  .training-envpresets__breadcrumb,
  .training-envpresets__header p {
    grid-column: 1 / -1;
  }

  .training-envpresets__breadcrumb {
    margin-bottom: 0;
  }

  .training-envpresets__title {
    grid-column: 1;
    grid-row: 2;
    margin-bottom: 0;
  }

  .training-envpresets__header-actions {
    grid-column: 2;
    grid-row: 2;
    width: auto;
    justify-self: end;
  }

  .training-envpresets__header-actions .training-envpresets__refresh {
    display: none;
  }

  .training-envpresets__header-actions > :last-child {
    flex: 0 0 auto;
  }

  .training-envpresets__toolbar-content {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: stretch;
  }

  .training-envpresets__toolbar-content > .training-envpresets__search-field {
    grid-column: 1;
    width: 100%;
  }

  .training-envpresets__toolbar-content > .training-envpresets__framework-filter,
  .training-envpresets__toolbar-content > .training-envpresets__status-filter,
  .training-envpresets__toolbar-content > .training-envpresets__reset-filter {
    display: none;
  }

  .training-envpresets__toolbar-content > .training-envpresets__mobile-filter {
    display: inline-flex;
    grid-column: 2;
    width: auto;
    min-width: 88px;
  }

  .training-envpresets__toolbar-content > .training-envpresets__framework-filter {
    min-width: 0;
  }

  .training-envpresets__pagination {
    align-items: flex-start;
    flex-direction: column;
    gap: 8px;
  }

  .training-envpresets__mobile-filter-dialog-body {
    display: grid;
    gap: 16px;
  }
}

@container env-presets (max-width: 1100px) {
  .training-envpresets__main-surface > .training-envpresets__list-card {
    border: 0;
    background: transparent;
    box-shadow: none;
  }

  .training-envpresets__table-list {
    display: none;
  }

  .training-envpresets__mobile-list {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
    padding: 0;
  }
}

@container env-presets (max-width: 640px) {
  .training-envpresets__mobile-list {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
