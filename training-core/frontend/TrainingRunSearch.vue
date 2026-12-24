<template>
  <v-container fluid class="training-run-search pa-0">
    <div class="training-run-search__toolbar d-flex align-center ga-3 mb-4">
      <h2 class="text-h6 mb-0">{{ t('training_core.runSearch.title', '运行搜索') }}</h2>
      <v-spacer />
      <v-btn variant="tonal" prepend-icon="mdi-refresh" :loading="loading" @click="search">
        {{ t('training_core.common.actions.refresh', '刷新') }}
      </v-btn>
      <v-btn variant="text" prepend-icon="mdi-bookmark-multiple" @click="showSavedViews = true">
        {{ t('training_core.runSearch.savedViews', '保存视图') }}
      </v-btn>
      <v-btn variant="text" prepend-icon="mdi-compare" @click="showCompare = true" :disabled="selectedRunIds.length < 2">
        {{ t('training_core.runSearch.compare', '对比') }} ({{ selectedRunIds.length }})
      </v-btn>
      <v-btn variant="text" prepend-icon="mdi-vector-combine" @click="showComparisonSets = true">
        {{ t('training_core.runSearch.comparisonSets', '对比集') }}
      </v-btn>
      <v-btn variant="text" prepend-icon="mdi-chart-scatter-plot" @click="showVisualize = true">
        {{ t('training_core.runSearch.visualize', '可视化') }}
      </v-btn>
    </div>

    <v-card variant="outlined" class="training-run-search__filters mb-4">
      <v-card-text class="pa-4">
        <div class="d-flex align-center justify-space-between flex-wrap ga-3 mb-4">
          <v-btn-toggle v-model="searchMode" mandatory density="compact" variant="outlined">
            <v-btn value="structured">{{ t('training_core.runSearch.structuredMode', '结构化筛选') }}</v-btn>
            <v-btn value="dsl">{{ t('training_core.runSearch.dslMode', '兼容 DSL') }}</v-btn>
          </v-btn-toggle>

          <v-btn
            v-if="structuredMode"
            variant="outlined"
            size="small"
            :prepend-icon="showAdvancedFilters ? 'mdi-chevron-up' : 'mdi-tune-variant'"
            @click="showAdvancedFilters = !showAdvancedFilters"
          >
            {{ showAdvancedFilters ? t('training_core.runSearch.hideAdvancedFilters', '收起高级过滤') : t('training_core.runSearch.moreFilters', '更多过滤条件') }}
            <v-chip
              v-if="activeAdvancedFilterCount > 0"
              size="x-small"
              color="primary"
              variant="tonal"
              class="ms-2"
            >
              {{ activeAdvancedFilterCount }}
            </v-chip>
          </v-btn>
        </div>

        <template v-if="structuredMode">
          <v-row dense>
            <v-col cols="12" md="3">
              <v-select
                v-model="structuredForm.experimentId"
                :items="experimentOptions"
                item-title="title"
                item-value="value"
                clearable
                :loading="filterOptionsLoading"
                :disabled="filterOptionsLoading || !experimentOptions.length"
                :label="t('training_core.runSearch.experimentSelect', '实验')"
                density="compact"
                variant="outlined"
                hide-details
              />
            </v-col>
            <v-col cols="12" md="3">
              <v-text-field v-model="structuredForm.statuses" :label="t('training_core.runSearch.statuses', '状态（逗号分隔）')" density="compact" variant="outlined" hide-details />
            </v-col>
            <v-col cols="12" md="3">
              <v-text-field v-model="structuredForm.frameworks" :label="t('training_core.runSearch.frameworks', '框架（逗号分隔）')" density="compact" variant="outlined" hide-details />
            </v-col>
            <v-col cols="12" md="3">
              <v-text-field v-model="structuredForm.names" :label="t('training_core.runSearch.names', '运行名称（逗号分隔）')" density="compact" variant="outlined" hide-details />
            </v-col>
          </v-row>

          <v-expand-transition>
            <div v-show="showAdvancedFilters" class="mt-3">
              <v-expansion-panels multiple variant="accordion" class="training-run-search__advanced-panels">
                <v-expansion-panel>
                  <v-expansion-panel-title>{{ t('training_core.runSearch.paramFilters', '参数过滤') }}</v-expansion-panel-title>
                  <v-expansion-panel-text>
                    <v-row v-for="filter in structuredForm.params" :key="filter.id" dense align="center" class="mb-2">
                      <v-col cols="12" md="4"><v-text-field v-model="filter.key" :label="t('training_core.runSearch.filterKey', '键名')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="12" md="3"><v-select v-model="filter.operator" :items="comparisonOperatorItems" :label="t('training_core.runSearch.operator', '操作符')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="10" md="4"><v-text-field v-model="filter.value" :label="t('training_core.runSearch.filterValue', '值')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="2" md="1"><v-btn icon="mdi-delete" color="error" variant="text" size="small" :title="t('training_core.common.actions.delete')" :aria-label="t('training_core.common.actions.delete')" @click="removeFilter('params', filter.id)" /></v-col>
                    </v-row>
                    <v-btn size="small" variant="text" prepend-icon="mdi-plus" @click="addFilter('params')">{{ t('training_core.runSearch.addFilter', '添加过滤条件') }}</v-btn>
                  </v-expansion-panel-text>
                </v-expansion-panel>

                <v-expansion-panel>
                  <v-expansion-panel-title>{{ t('training_core.runSearch.metricFilters', '指标过滤') }}</v-expansion-panel-title>
                  <v-expansion-panel-text>
                    <v-row v-for="filter in structuredForm.metrics" :key="filter.id" dense align="center" class="mb-2">
                      <v-col cols="12" md="3"><v-text-field v-model="filter.key" :label="t('training_core.runSearch.metricName', '指标名')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="12" md="3"><v-select v-model="filter.operator" :items="metricOperatorItems" :label="t('training_core.runSearch.operator', '操作符')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="12" md="2"><v-select v-model="filter.aggregation" :items="aggregationItems" :label="t('training_core.runSearch.aggregation', '聚合')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="10" md="3"><v-text-field v-model="filter.value" :label="t('training_core.runSearch.filterValue', '值')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="2" md="1"><v-btn icon="mdi-delete" color="error" variant="text" size="small" :title="t('training_core.common.actions.delete')" :aria-label="t('training_core.common.actions.delete')" @click="removeFilter('metrics', filter.id)" /></v-col>
                    </v-row>
                    <v-btn size="small" variant="text" prepend-icon="mdi-plus" @click="addFilter('metrics')">{{ t('training_core.runSearch.addFilter', '添加过滤条件') }}</v-btn>
                  </v-expansion-panel-text>
                </v-expansion-panel>

                <v-expansion-panel>
                  <v-expansion-panel-title>{{ t('training_core.runSearch.tags', '标签过滤') }}</v-expansion-panel-title>
                  <v-expansion-panel-text>
                    <v-row v-for="filter in structuredForm.tags" :key="filter.id" dense align="center" class="mb-2">
                      <v-col cols="12" md="4"><v-text-field v-model="filter.key" :label="t('training_core.runSearch.filterKey', '键名')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="12" md="3"><v-select v-model="filter.operator" :items="tagOperatorItems" :label="t('training_core.runSearch.operator', '操作符')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="10" md="4"><v-text-field v-model="filter.value" :label="t('training_core.runSearch.filterValue', '值')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="2" md="1"><v-btn icon="mdi-delete" color="error" variant="text" size="small" :title="t('training_core.common.actions.delete')" :aria-label="t('training_core.common.actions.delete')" @click="removeFilter('tags', filter.id)" /></v-col>
                    </v-row>
                    <v-btn size="small" variant="text" prepend-icon="mdi-plus" @click="addFilter('tags')">{{ t('training_core.runSearch.addFilter', '添加过滤条件') }}</v-btn>
                    <div class="text-caption text-medium-emphasis mt-1">{{ t('training_core.runSearch.likeHint', 'like 仅支持 * 和 ? 通配符，不执行原始正则') }}</div>
                  </v-expansion-panel-text>
                </v-expansion-panel>

                <v-expansion-panel>
                  <v-expansion-panel-title>{{ t('training_core.runSearch.datasetFilters', '数据集过滤') }}</v-expansion-panel-title>
                  <v-expansion-panel-text>
                    <v-row dense>
                      <v-col cols="12" md="4">
                        <v-select
                          v-model="structuredForm.datasetVersionIds"
                          :items="datasetVersionOptions"
                          item-title="title"
                          item-value="value"
                          multiple
                          chips
                          closable-chips
                          clearable
                          :loading="filterOptionsLoading"
                          :disabled="filterOptionsLoading || !datasetVersionOptions.length"
                          :label="t('training_core.runSearch.datasetVersionSelect', '数据集版本')"
                          density="compact"
                          variant="outlined"
                          hide-details
                        />
                      </v-col>
                      <v-col cols="12" md="4"><v-text-field v-model="structuredForm.datasetRoles" :label="t('training_core.runSearch.datasetRoles', '数据角色')" density="compact" variant="outlined" hide-details /></v-col>
                      <v-col cols="12" md="4"><v-text-field v-model="structuredForm.datasetSliceRefs" :label="t('training_core.runSearch.datasetSliceRefs', '切片引用')" density="compact" variant="outlined" hide-details /></v-col>
                    </v-row>
                  </v-expansion-panel-text>
                </v-expansion-panel>

                <v-expansion-panel>
                  <v-expansion-panel-title>{{ t('training_core.runSearch.modelFilters', '模型过滤') }}</v-expansion-panel-title>
                  <v-expansion-panel-text>
                    <v-row dense>
                      <v-col cols="12" md="4">
                        <v-select
                          v-model="structuredForm.modelVersionIds"
                          :items="modelVersionOptions"
                          item-title="title"
                          item-value="value"
                          multiple
                          chips
                          closable-chips
                          clearable
                          :loading="filterOptionsLoading"
                          :disabled="filterOptionsLoading || !modelVersionOptions.length"
                          :label="t('training_core.runSearch.modelVersionSelect', '模型版本')"
                          density="compact"
                          variant="outlined"
                          hide-details
                        />
                      </v-col>
                      <v-col cols="12" md="4">
                        <v-select
                          v-model="structuredForm.registeredModelIds"
                          :items="registeredModelOptions"
                          item-title="title"
                          item-value="value"
                          multiple
                          chips
                          closable-chips
                          clearable
                          :loading="filterOptionsLoading"
                          :disabled="filterOptionsLoading || !registeredModelOptions.length"
                          :label="t('training_core.runSearch.registeredModelSelect', '注册模型')"
                          density="compact"
                          variant="outlined"
                          hide-details
                        />
                      </v-col>
                      <v-col cols="12" md="4"><v-select v-model="structuredForm.modelStages" :items="modelStageItems" multiple chips closable-chips :label="t('training_core.runSearch.modelStages', '模型阶段')" density="compact" variant="outlined" hide-details /></v-col>
                    </v-row>
                  </v-expansion-panel-text>
                </v-expansion-panel>
              </v-expansion-panels>
            </div>
          </v-expand-transition>
        </template>

        <template v-else>
          <v-text-field
            v-model="query"
            :label="t('training_core.runSearch.queryLabel', '搜索 DSL')"
            :placeholder="queryPlaceholder"
            variant="outlined"
            density="compact"
            hide-details
            append-inner-icon="mdi-magnify"
            @click:append-inner="search"
            @keydown.enter="search"
          />
          <div class="text-caption text-medium-emphasis mt-1">
            {{ t('training_core.runSearch.queryHint', '支持字段: status, framework, source, name, tag.<key>, param.<key>, metric.<name>.min/max/last') }}
          </div>
        </template>

        <v-alert v-if="filterOptionsError" type="warning" variant="tonal" density="compact" class="mt-3">
          {{ filterOptionsError }}
          <template #append><v-btn variant="text" size="small" :loading="filterOptionsLoading" @click="loadFilterOptions">{{ t('training_core.common.actions.retry') }}</v-btn></template>
        </v-alert>

        <div class="d-flex justify-end align-center flex-wrap ga-2 mt-4">
          <v-btn
            v-if="hasActiveFilters"
            variant="text"
            prepend-icon="mdi-filter-off-outline"
            :disabled="loading"
            @click="resetFilters"
          >
            {{ t('training_core.common.actions.reset', '重置') }}
          </v-btn>
          <v-btn color="primary" variant="flat" prepend-icon="mdi-magnify" :loading="loading" @click="search">
            {{ t('training_core.runSearch.searchAction', '搜索') }}
          </v-btn>
        </div>
      </v-card-text>
    </v-card>

    <v-alert v-if="searchError" type="error" variant="tonal" class="mb-3" role="alert">{{ searchError }}</v-alert>
    <v-card variant="outlined">
      <v-data-table
        class="sm-list-table--page"
        :items="items"
        :headers="headers"
        :loading="loading"
        item-value="id"
        :items-per-page="pageSize"
        show-select
        v-model="selectedRunIds"
        @click:row="openRun"
      >
        <template #[`item.data-table-select`]="{ item, internalItem, toggleSelect }">
          <v-checkbox-btn
            :model-value="selectedRunIds.includes(item.id)"
            :aria-label="displayIdentity(item)"
            @click.stop
            @update:model-value="toggleSelect(internalItem)"
          />
        </template>
        <template #[`item.name`]="{ item }"><span class="d-block text-truncate" style="max-width: 20rem" :title="displayIdentity(item)">{{ displayIdentity(item) }}</span></template>
        <template #[`item.status`]="{ item }">
          <v-chip size="small" :color="statusColor(item.status)" variant="tonal">{{ statusLabel(item.status) }}</v-chip>
        </template>
        <template #[`item.framework`]="{ item }">
          <span>{{ item.framework || '-' }}</span>
        </template>
        <template #[`item.started_at`]="{ item }">
          <span>{{ formatTime(item.started_at) || formatTime(item.created_at) }}</span>
        </template>
        <template #no-data>
          <div class="d-flex flex-column align-center text-center py-8 px-4 text-medium-emphasis">
            <v-icon icon="mdi-magnify" size="36" class="mb-2 opacity-60" />
            <div class="text-body-2">{{ searchError || t('training_core.runSearch.empty', '输入搜索条件后点击搜索') }}</div>
          </div>
        </template>
      </v-data-table>
    </v-card>

    <div v-if="total > 0" class="d-flex align-center ga-3 mt-4">
      <span class="text-caption text-medium-emphasis">{{ t('training_core.runSearch.total', '共') }} {{ total }} {{ t('training_core.runSearch.runs', '条') }}</span>
      <v-spacer />
      <v-btn icon="mdi-chevron-left" variant="text" size="small" :disabled="offset === 0" @click="prevPage" />
      <span class="text-caption">{{ offset + 1 }}-{{ Math.min(offset + pageSize, total) }}</span>
      <v-btn icon="mdi-chevron-right" variant="text" size="small" :disabled="offset + pageSize >= total" @click="nextPage" />
    </div>

    <v-dialog v-model="showCompare" max-width="900">
      <v-card>
        <v-card-title class="d-flex align-center">
          {{ t('training_core.runSearch.compareTitle', '运行对比') }}
          <v-spacer />
          <v-btn icon="mdi-close" variant="text" @click="showCompare = false" />
        </v-card-title>
        <v-card-text>
          <div v-if="compareResult">
            <h4 class="text-subtitle-1 mb-2">{{ t('training_core.runSearch.runs', '运行') }}</h4>
            <v-table density="compact" class="mb-4">
              <thead>
                <tr>
                  <th>{{ t('training_core.runSearch.runName', '名称') }}</th>
                  <th>{{ t('training_core.runList.headers.status', '状态') }}</th>
                  <th>{{ t('training_core.runList.headers.framework', '框架') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="run in compareResult.runs" :key="run.id">
                  <td>{{ displayIdentity(run) }}</td>
                  <td><v-chip size="x-small" :color="statusColor(run.status)" variant="tonal">{{ statusLabel(run.status) }}</v-chip></td>
                  <td>{{ run.framework || '-' }}</td>
                </tr>
              </tbody>
            </v-table>

            <h4 class="text-subtitle-1 mb-2">{{ t('training_core.runSearch.params', '参数对比') }}</h4>
            <v-table density="compact" class="mb-4">
              <thead>
                <tr>
                  <th>{{ t('training_core.runSearch.paramKey', '参数') }}</th>
                  <td v-for="run in compareResult.runs" :key="run.id">{{ displayIdentity(run) }}</td>
                </tr>
              </thead>
              <tbody>
                <tr v-for="param in compareResult.params" :key="param.key">
                  <th>{{ param.key }}</th>
                  <td v-for="run in compareResult.runs" :key="run.id">{{ param.values[run.id] || '-' }}</td>
                </tr>
              </tbody>
            </v-table>

            <h4 class="text-subtitle-1 mb-2">{{ t('training_core.runSearch.metrics', '指标排名') }}</h4>
            <div v-for="(info, name) in compareResult.rankings" :key="name" class="mb-2">
              <div class="text-body-2">
                <strong>{{ name }}</strong> ({{ info.direction }})
              </div>
              <v-chip v-for="item in info.items" :key="item.run_id" size="x-small" class="mr-1" :color="item.run_id === info.best_run_id ? 'success' : 'default'" variant="tonal">
                {{ runLabelById(item.run_id, compareResult.runs) }}: {{ Number(item.value).toFixed(4) }}
              </v-chip>
            </div>
          </div>
          <v-progress-linear v-else-if="compareLoading" indeterminate />
        </v-card-text>
      </v-card>
    </v-dialog>

    <v-dialog v-model="showSavedViews" max-width="700">
      <v-card>
        <v-card-title class="d-flex align-center">
          {{ t('training_core.runSearch.savedViewsTitle', '保存的搜索视图') }}
          <v-spacer />
          <v-btn icon="mdi-close" variant="text" @click="showSavedViews = false" />
        </v-card-title>
        <v-card-text>
          <v-list>
            <v-list-item v-for="view in savedViews" :key="view.id" @click="applyView(view)">
              <template #prepend>
                <v-icon :icon="view.is_shared ? 'mdi-share-variant' : 'mdi-lock'" />
              </template>
              <v-list-item-title>{{ view.name }}</v-list-item-title>
              <v-list-item-subtitle>{{ viewSummary(view) }}</v-list-item-subtitle>
              <template #append>
                <v-btn icon="mdi-delete" color="error" variant="text" size="small" :title="t('training_core.common.actions.delete')" :aria-label="t('training_core.common.actions.delete')" @click.stop="deleteView(view)" />
              </template>
            </v-list-item>
            <v-list-item v-if="!savedViews.length">
              <div class="text-center text-medium-emphasis pa-4">
                {{ t('training_core.runSearch.noSavedViews', '暂无保存视图') }}
              </div>
            </v-list-item>
          </v-list>
          <v-divider class="my-3" />
          <v-text-field
            v-model="newViewName"
            :label="t('training_core.runSearch.viewName', '视图名称')"
            density="compact"
            variant="outlined"
            hide-details
          />
          <v-checkbox
            v-model="newViewShared"
            :label="t('training_core.runSearch.shared', '共享给项目成员')"
            density="compact"
            hide-details
          />
          <v-btn variant="tonal" class="mt-2" prepend-icon="mdi-content-save" @click="saveView">
            {{ t('training_core.runSearch.saveView', '保存当前搜索') }}
          </v-btn>
        </v-card-text>
      </v-card>
    </v-dialog>

    <v-dialog v-model="showVisualize" max-width="900">
      <v-card>
        <v-card-title class="d-flex align-center">
          {{ t('training_core.runSearch.visualizeTitle', '运行可视化数据') }}
          <v-spacer />
          <v-btn icon="mdi-close" variant="text" @click="showVisualize = false" />
        </v-card-title>
        <v-card-text>
          <div class="d-flex align-center ga-2 mb-3 flex-wrap">
            <v-chip size="small" variant="tonal">
              {{ t('training_core.runSearch.selectedRuns', '已选运行') }}: {{ visualRunIds.length }}
            </v-chip>
            <v-chip v-if="runCount !== null" size="small" variant="tonal" color="primary">
              {{ t('training_core.runSearch.matchingRuns', '匹配运行') }}: {{ runCount }}
            </v-chip>
            <v-spacer />
            <v-btn size="small" variant="tonal" prepend-icon="mdi-counter" :loading="visualizeLoading" @click="loadRunCount">
              {{ t('training_core.runSearch.countRuns', '统计数量') }}
            </v-btn>
            <v-btn size="small" variant="tonal" prepend-icon="mdi-chart-timeline-variant" :disabled="visualRunIds.length < 2" :loading="visualizeLoading" @click="loadParallelCoordinates">
              {{ t('training_core.runSearch.parallelCoordinates', '平行坐标') }}
            </v-btn>
          </div>

          <v-row dense class="mb-3">
            <v-col cols="12" md="4">
              <v-text-field v-model="visualizeForm.x_axis" :label="t('training_core.runSearch.xAxis', 'X 轴')" density="compact" variant="outlined" hide-details />
            </v-col>
            <v-col cols="12" md="4">
              <v-text-field v-model="visualizeForm.y_axis" :label="t('training_core.runSearch.yAxis', 'Y 轴')" density="compact" variant="outlined" hide-details />
            </v-col>
            <v-col cols="12" md="3">
              <v-text-field v-model="visualizeForm.color_by" :label="t('training_core.runSearch.colorBy', '颜色维度')" density="compact" variant="outlined" hide-details />
            </v-col>
            <v-col cols="12" md="1" class="d-flex align-center">
              <v-btn icon="mdi-chart-scatter-plot" variant="tonal" :disabled="visualRunIds.length < 2" :loading="visualizeLoading" @click="loadScatterPlot">
                <v-tooltip activator="parent" location="top">{{ t('training_core.runSearch.scatter', '散点图') }}</v-tooltip>
              </v-btn>
            </v-col>
          </v-row>

          <v-alert v-if="visualRunIds.length < 2" type="info" variant="tonal" class="mb-3">
            {{ t('training_core.runSearch.visualizeNeedRuns', '请选择至少两个运行，或先执行搜索后使用当前页结果') }}
          </v-alert>

          <div v-if="parallelResult" class="mb-4">
            <h4 class="text-subtitle-2 mb-2">{{ t('training_core.runSearch.parallelPreview', '平行坐标数据预览') }}</h4>
            <PluginChart v-if="parallelChartOption" :option="parallelChartOption" :height="320" class="mb-3" />
            <v-table density="compact">
              <thead>
                <tr>
                  <th>{{ t('training_core.runSearch.runName', '名称') }}</th>
                  <th v-for="dim in parallelResult.dimensions.slice(0, 6)" :key="dim.name">{{ dim.name }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="point in parallelResult.points" :key="point.run_id">
                  <td>{{ runDisplayName(point.run_name, parallelResult.points.indexOf(point)) }}</td>
                  <td v-for="dim in parallelResult.dimensions.slice(0, 6)" :key="dim.name">{{ point.values[dim.name] ?? '-' }}</td>
                </tr>
              </tbody>
            </v-table>
          </div>

          <div v-if="scatterResult">
            <h4 class="text-subtitle-2 mb-2">{{ t('training_core.runSearch.scatterPreview', '散点数据预览') }}</h4>
            <PluginChart v-if="scatterChartOption" :option="scatterChartOption" :height="320" class="mb-3" />
            <v-table density="compact">
              <thead>
                <tr>
                  <th>{{ t('training_core.runSearch.runName', '名称') }}</th>
                  <th>{{ scatterResult.x_axis.name }}</th>
                  <th>{{ scatterResult.y_axis.name }}</th>
                  <th v-if="scatterResult.color_by">{{ scatterResult.color_by.name }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="point in scatterResult.points" :key="point.run_id">
                  <td>{{ runDisplayName(point.run_name, scatterResult.points.indexOf(point)) }}</td>
                  <td>{{ point.x ?? '-' }}</td>
                  <td>{{ point.y ?? '-' }}</td>
                  <td v-if="scatterResult.color_by">{{ point.color ?? '-' }}</td>
                </tr>
              </tbody>
            </v-table>
          </div>
        </v-card-text>
      </v-card>
    </v-dialog>

    <v-dialog v-model="showComparisonSets" max-width="760">
      <v-card>
        <v-card-title class="d-flex align-center">
          {{ t('training_core.runSearch.comparisonSetsTitle', '保存的运行对比集') }}
          <v-spacer />
          <v-btn icon="mdi-close" variant="text" @click="showComparisonSets = false" />
        </v-card-title>
        <v-card-text>
          <v-list>
            <v-list-item v-for="set in comparisonSets" :key="set.id" @click="applyComparisonSet(set)">
              <template #prepend>
                <v-icon icon="mdi-vector-combine" />
              </template>
              <v-list-item-title>{{ set.name }}</v-list-item-title>
              <v-list-item-subtitle>{{ set.run_ids.length }} {{ t('training_core.runSearch.runs', '条') }}</v-list-item-subtitle>
              <template #append>
                <v-btn icon="mdi-content-save-edit" variant="text" size="small" :disabled="selectedRunIds.length < 2" @click.stop="updateComparisonSet(set)" />
                <v-btn icon="mdi-delete" color="error" variant="text" size="small" :title="t('training_core.common.actions.delete')" :aria-label="t('training_core.common.actions.delete')" @click.stop="deleteComparisonSet(set)" />
              </template>
            </v-list-item>
            <v-list-item v-if="!comparisonSets.length">
              <div class="text-center text-medium-emphasis pa-4">
                {{ t('training_core.runSearch.noComparisonSets', '暂无对比集') }}
              </div>
            </v-list-item>
          </v-list>
          <v-divider class="my-3" />
          <v-text-field
            v-model="newComparisonSetName"
            :label="t('training_core.runSearch.comparisonSetName', '对比集名称')"
            density="compact"
            variant="outlined"
            hide-details
          />
          <v-btn variant="tonal" class="mt-2" prepend-icon="mdi-content-save" :disabled="selectedRunIds.length < 2" @click="createComparisonSet">
            {{ t('training_core.runSearch.saveComparisonSet', '保存当前对比') }}
          </v-btn>
        </v-card-text>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, computed, watch } from 'vue'
import { useRouter } from 'vue-router'
import { PluginChart } from '@tenon/plugin-ui'
import { trainingApiErrorMessage, useTrainingApi, type TrainingHttpClient } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { loadProjectDatasetReferences } from './composables/loadProjectDatasetReferences.ts'
import { parseModelVersions, parseRegisteredModels } from './composables/modelRegistryParsers.ts'
import type { ModelVersion, RegisteredModel } from './types/modelRegistry.ts'
import { formatRunDisplayName, type RunDisplayIdentity } from './utils/runTracking.ts'

interface RunItem extends RunDisplayIdentity {
  id: string
  project_id: string
  experiment_id: string
  name: string
  status: string
  source: string
  framework: string
  created_by_user_id: number
  started_at?: string | null
  created_at?: string | null
}

interface SearchResult {
  items: RunItem[]
  total: number
  query?: string
  structured_query?: StructuredSearchPayload
  limit: number
  offset: number
}

type SearchMode = 'structured' | 'dsl'
type ComparisonOperator = 'eq' | 'ne' | 'lt' | 'lte' | 'gt' | 'gte' | 'in' | 'like'
type MetricAggregation = 'min' | 'max' | 'last'
type FilterCollection = 'params' | 'metrics' | 'tags'
type ScalarValue = string | number | boolean

interface StructuredFilterRow {
  id: number
  key: string
  operator: ComparisonOperator
  value: string
  aggregation: MetricAggregation
}

interface StructuredRunSearchForm {
  experimentId: string
  statuses: string
  frameworks: string
  sources: string
  names: string
  params: StructuredFilterRow[]
  metrics: StructuredFilterRow[]
  tags: StructuredFilterRow[]
  datasetVersionIds: string[]
  datasetRoles: string
  datasetSliceRefs: string
  modelVersionIds: string[]
  registeredModelIds: string[]
  modelStages: string[]
}

interface SearchSelectOption {
  title: string
  value: string
}

interface ExperimentFilterItem {
  id: string
  name: string
}

interface DatasetFilterItem {
  id: string
  name: string
}

interface DatasetVersionFilterItem {
  id: string
  version?: string
}

interface PaginatedResponse<TItem> {
  list?: TItem[]
}

interface ComparisonExpression {
  operator: ComparisonOperator
  value: ScalarValue | ScalarValue[]
  aggregation?: MetricAggregation
}

interface StructuredSearchPayload {
  experiment_id?: string
  statuses: string[]
  frameworks: string[]
  sources: string[]
  names: string[]
  params: Record<string, ComparisonExpression>
  metrics: Record<string, ComparisonExpression>
  tags: Record<string, ComparisonExpression>
  dataset?: { version_ids: string[]; roles: string[]; slice_refs: string[] }
  model?: { version_ids: string[]; registered_model_ids: string[]; stages: string[] }
  sort_by: 'created_at'
  sort_desc: true
  limit: number
  offset: number
}

interface SavedViewQuery {
  mode?: SearchMode
  query?: string
  structured_form?: StructuredRunSearchForm
  sort_by: string
  sort_desc: boolean
  experiment_id?: string
}

interface SavedView {
  id: string
  name: string
  query: SavedViewQuery
  is_shared: boolean
}

interface CompareResult {
  runs: Array<RunDisplayIdentity & { status: string; framework: string }>
  params: Array<{ key: string; values: Record<string, string> }>
  rankings: Record<string, { direction: string; items: Array<{ run_id: string; value: string }>; best_run_id: string | null }>
}

interface ComparisonSet {
  id: string
  name: string
  run_ids: string[]
  metric_names: string[]
  param_keys: string[]
}

interface ParallelCoordinatesResult {
  dimensions: Array<{ name: string; kind: string; key: string; direction?: string }>
  points: Array<{ run_id: string; run_name: string; values: Record<string, string | null> }>
}

interface ScatterResult {
  x_axis: { name: string; kind: string; key: string }
  y_axis: { name: string; kind: string; key: string }
  color_by: { name: string; kind: string; key: string } | null
  points: Array<{ run_id: string; run_name: string; x: string | null; y: string | null; color: string | null }>
}

const props = defineProps<{ projectId: string }>()
const router = useRouter()
const { apiCall, showError } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const searchMode = ref<SearchMode>('structured')
const structuredMode = computed(() => searchMode.value === 'structured')
const showAdvancedFilters = ref(false)
const query = ref('')
let nextFilterId = 1
const structuredForm = ref<StructuredRunSearchForm>(createStructuredForm())

function countFilledRows(rows: StructuredFilterRow[]): number {
  return rows.filter(row => row.key.trim().length > 0 || row.value.trim().length > 0).length
}

const activeAdvancedFilterCount = computed(() => {
  const form = structuredForm.value
  let count =
    countFilledRows(form.params) +
    countFilledRows(form.metrics) +
    countFilledRows(form.tags) +
    form.datasetVersionIds.length +
    form.modelVersionIds.length +
    form.registeredModelIds.length +
    form.modelStages.length
  if (form.datasetRoles.trim()) count += 1
  if (form.datasetSliceRefs.trim()) count += 1
  return count
})

const hasActiveFilters = computed(() => {
  if (!structuredMode.value) return query.value.trim().length > 0
  const form = structuredForm.value
  return (
    Boolean(form.experimentId) ||
    Boolean(form.statuses.trim()) ||
    Boolean(form.frameworks.trim()) ||
    Boolean(form.names.trim()) ||
    activeAdvancedFilterCount.value > 0
  )
})

function resetFilters(): void {
  if (structuredMode.value) {
    structuredForm.value = createStructuredForm()
  } else {
    query.value = ''
  }
  offset.value = 0
  selectedRunIds.value = []
  void search()
}
const filterOptionsLoading = ref(false)
const filterOptionsError = ref('')
const experimentOptions = ref<SearchSelectOption[]>([])
const datasetVersionOptions = ref<SearchSelectOption[]>([])
const registeredModelOptions = ref<SearchSelectOption[]>([])
const modelVersionOptions = ref<SearchSelectOption[]>([])
const items = ref<RunItem[]>([])
const total = ref(0)
const offset = ref(0)
const pageSize = 50
const selectedRunIds = ref<string[]>([])
const searchError = ref('')
let searchSerial = 0

const showCompare = ref(false)
const compareLoading = ref(false)
const compareResult = ref<CompareResult | null>(null)

const showSavedViews = ref(false)
const savedViews = ref<SavedView[]>([])
const newViewName = ref('')
const newViewShared = ref(false)
const showComparisonSets = ref(false)
const comparisonSets = ref<ComparisonSet[]>([])
const newComparisonSetName = ref('')
const showVisualize = ref(false)
const visualizeLoading = ref(false)
const runCount = ref<number | null>(null)
const parallelResult = ref<ParallelCoordinatesResult | null>(null)
const scatterResult = ref<ScatterResult | null>(null)
const visualizeForm = ref({
  x_axis: 'metric.loss',
  y_axis: 'metric.accuracy',
  color_by: '',
})

const headers = computed(() => [
  { title: t('training_core.runList.headers.name', 'Run'), key: 'name' },
  { title: t('training_core.runList.headers.status', '状态'), key: 'status' },
  { title: t('training_core.runList.headers.framework', '框架'), key: 'framework' },
  { title: t('training_core.runList.headers.startedAt', '开始时间'), key: 'started_at' },
])
const queryPlaceholder = computed(() => t('training_core.runSearch.queryPlaceholder', 'status = "running" and param.lr > 0.001'))
const comparisonOperatorItems: Array<{ title: string; value: ComparisonOperator }> = [
  { title: '=', value: 'eq' },
  { title: '!=', value: 'ne' },
  { title: '<', value: 'lt' },
  { title: '<=', value: 'lte' },
  { title: '>', value: 'gt' },
  { title: '>=', value: 'gte' },
  { title: 'in', value: 'in' },
  { title: 'like (*, ?)', value: 'like' },
]
const metricOperatorItems = comparisonOperatorItems.filter(item => !['in', 'like'].includes(item.value))
const tagOperatorItems = comparisonOperatorItems.filter(item => ['eq', 'ne', 'in', 'like'].includes(item.value))
const aggregationItems: MetricAggregation[] = ['last', 'min', 'max']
const modelStageItems = ['none', 'dev', 'staging', 'prod', 'archived']

function createFilter(operator: ComparisonOperator = 'eq'): StructuredFilterRow {
  return { id: nextFilterId++, key: '', operator, value: '', aggregation: 'last' }
}

function createStructuredForm(): StructuredRunSearchForm {
  return {
    experimentId: '', statuses: '', frameworks: '', sources: '', names: '',
    params: [createFilter()], metrics: [], tags: [],
    datasetVersionIds: [], datasetRoles: '', datasetSliceRefs: '',
    modelVersionIds: [], registeredModelIds: [], modelStages: [],
  }
}

function normalizeStringArray(value: unknown): string[] {
  if (Array.isArray(value)) return value.filter(item => typeof item === 'string').map(item => item.trim()).filter(Boolean)
  if (typeof value === 'string') return splitCsv(value)
  return []
}

function addFilter(collection: FilterCollection): void {
  structuredForm.value[collection].push(createFilter(collection === 'tags' ? 'like' : 'eq'))
}

function removeFilter(collection: FilterCollection, filterId: number): void {
  structuredForm.value[collection] = structuredForm.value[collection].filter(filter => filter.id !== filterId)
}

function splitCsv(value: string): string[] {
  return value.split(',').map(item => item.trim()).filter(Boolean)
}

function parseScalar(value: string): ScalarValue {
  const normalized = value.trim()
  if (normalized === 'true') return true
  if (normalized === 'false') return false
  if (/^-?(?:\d+\.?\d*|\d*\.\d+)$/.test(normalized)) return Number(normalized)
  return normalized
}

function buildExpressions(
  rows: StructuredFilterRow[],
  kind: FilterCollection,
): Record<string, ComparisonExpression> {
  const expressions: Record<string, ComparisonExpression> = {}
  for (const row of rows) {
    const key = row.key.trim()
    if (!key) continue
    if (expressions[key]) {
      throw new Error(t('training_core.runSearch.duplicateFilter', `过滤键重复: ${key}`, { key }))
    }
    let value: ScalarValue | ScalarValue[]
    if (row.operator === 'in') {
      value = splitCsv(row.value).map(item => kind === 'tags' ? item : parseScalar(item))
    } else if (kind === 'metrics') {
      const metricValue = Number(row.value)
      if (!Number.isFinite(metricValue)) {
        throw new Error(t('training_core.runSearch.invalidMetricValue', `指标 ${key} 必须是数值`, { key }))
      }
      value = metricValue
    } else if (kind === 'tags' || row.operator === 'like') {
      value = row.value.trim()
    } else {
      value = parseScalar(row.value)
    }
    expressions[key] = {
      operator: row.operator,
      value,
      ...(kind === 'metrics' ? { aggregation: row.aggregation } : {}),
    }
  }
  return expressions
}

function buildStructuredPayload(limit = pageSize, currentOffset = offset.value): StructuredSearchPayload {
  const form = structuredForm.value
  const dataset = {
    version_ids: normalizeStringArray(form.datasetVersionIds),
    roles: splitCsv(form.datasetRoles),
    slice_refs: splitCsv(form.datasetSliceRefs),
  }
  const model = {
    version_ids: normalizeStringArray(form.modelVersionIds),
    registered_model_ids: normalizeStringArray(form.registeredModelIds),
    stages: [...form.modelStages],
  }
  const payload: StructuredSearchPayload = {
    statuses: splitCsv(form.statuses),
    frameworks: splitCsv(form.frameworks),
    sources: splitCsv(form.sources),
    names: splitCsv(form.names),
    params: buildExpressions(form.params, 'params'),
    metrics: buildExpressions(form.metrics, 'metrics'),
    tags: buildExpressions(form.tags, 'tags'),
    sort_by: 'created_at',
    sort_desc: true,
    limit,
    offset: currentOffset,
  }
  if (form.experimentId.trim()) payload.experiment_id = form.experimentId.trim()
  if (dataset.version_ids.length || dataset.roles.length || dataset.slice_refs.length) payload.dataset = dataset
  if (model.version_ids.length || model.registered_model_ids.length || model.stages.length) payload.model = model
  return payload
}

function datasetVersionTitle(dataset: DatasetFilterItem, version: DatasetVersionFilterItem, index: number): string {
  const versionLabel = version.version?.trim()
    || t('training_core.runSearch.versionFallback', '版本 {number}', { number: index + 1 })
  return `${dataset.name} / ${versionLabel}`
}

function modelVersionTitle(model: RegisteredModel, version: ModelVersion): string {
  return `${model.name} / v${version.version}`
}

/** 加载当前项目内可读资源，选择器展示名称，提交时才转换为后端所需 ID。 */
let filterRequestSerial = 0
onBeforeUnmount(() => { ++filterRequestSerial })
async function loadFilterOptions(): Promise<void> {
  const serial = ++filterRequestSerial
  const projectId = props.projectId
  filterOptionsLoading.value = true
  filterOptionsError.value = ''
  try {
    const [experimentsResponse, datasetsResponse, modelsResponse] = await Promise.all([
      apiCall<PaginatedResponse<ExperimentFilterItem>>(
        client => client.get<PaginatedResponse<ExperimentFilterItem>>(trainingEndpoints.projects.experiments(props.projectId)),
        { silent: true },
      ).catch(() => null),
      loadProjectDatasetReferences(apiCall, projectId, () => serial === filterRequestSerial && projectId === props.projectId).catch(() => null),
      apiCall<unknown>(
        client => client.get<unknown>(trainingEndpoints.models.list(props.projectId)),
        { silent: true },
      ).catch(() => null),
    ])

    if (serial !== filterRequestSerial || projectId !== props.projectId) return
    const optionErrors: string[] = []
    if (experimentsResponse) {
      experimentOptions.value = (experimentsResponse.list || []).map((item, index) => ({
        title: item.name?.trim() || t('training_core.runSearch.unnamedExperiment', '未命名实验 {number}', { number: index + 1 }),
        value: item.id,
      }))
    } else {
      experimentOptions.value = []
      optionErrors.push(t('training_core.runSearch.experimentsLoadFailed', '实验筛选项加载失败'))
    }

    if (!datasetsResponse) optionErrors.push(t('training_core.runSearch.datasetsLoadFailed', '数据集筛选项加载失败'))
    datasetVersionOptions.value = (datasetsResponse || []).flatMap(({ dataset, versions }) => (
      versions.map((version, index) => ({
        title: datasetVersionTitle(dataset, version, index),
        value: version.id,
      }))
    ))
    if (datasetsResponse === null) {
      optionErrors.push(t('training_core.runSearch.datasetVersionsLoadFailed', '部分数据集版本筛选项加载失败'))
    }

    let models: RegisteredModel[] = []
    if (modelsResponse) {
      try {
        models = parseRegisteredModels(modelsResponse)
        registeredModelOptions.value = models.map((model, index) => ({
          title: model.name.trim() || t('training_core.runSearch.unnamedModel', '未命名模型 {number}', { number: index + 1 }),
          value: model.id,
        }))
      } catch {
        registeredModelOptions.value = []
        optionErrors.push(t('training_core.runSearch.modelsLoadFailed', '模型筛选项响应格式无效'))
      }
    } else {
      registeredModelOptions.value = []
      optionErrors.push(t('training_core.runSearch.modelsLoadFailed', '模型筛选项加载失败'))
    }

    const modelResults = await Promise.all(models.map(async (model) => {
      const response = await apiCall<unknown>(
        client => client.get<unknown>(trainingEndpoints.modelVersions.list(model.id)),
        { silent: true },
      ).catch(() => null)
      if (!response) return { model, versions: [], failed: true }
      try {
        return { model, versions: parseModelVersions(response), failed: false }
      } catch {
        return { model, versions: [], failed: true }
      }
    }))
    if (serial !== filterRequestSerial || projectId !== props.projectId) return
    modelVersionOptions.value = modelResults.flatMap(({ model, versions }) => (
      versions.map(version => ({ title: modelVersionTitle(model, version), value: version.id }))
    ))
    if (modelResults.some(result => result.failed)) {
      optionErrors.push(t('training_core.runSearch.modelVersionsLoadFailed', '部分模型版本筛选项加载失败'))
    }
    if (serial !== filterRequestSerial || projectId !== props.projectId) return
    filterOptionsError.value = optionErrors.join('；')
  } finally {
    if (serial === filterRequestSerial) filterOptionsLoading.value = false
  }
}

const visualRunIds = computed(() => (
  selectedRunIds.value.length >= 2
    ? selectedRunIds.value.slice(0, 30)
    : items.value.slice(0, 30).map(item => item.id)
))

async function search() {
  const serial = ++searchSerial
  searchError.value = ''
  loading.value = true
  try {
    let request: (client: TrainingHttpClient) => Promise<SearchResult>
    if (structuredMode.value) {
      const payload = buildStructuredPayload()
      request = client => client.post<SearchResult>(trainingEndpoints.runSearch.structured(props.projectId), payload)
    } else {
      const params: Record<string, string | number | boolean | null | undefined> = {
        query: query.value,
        limit: pageSize,
        offset: offset.value,
      }
      request = client => client.get<SearchResult>(trainingEndpoints.runSearch.search(props.projectId, params))
    }
    const resp = await apiCall<SearchResult>(
      request,
      { silent: true },
    )
    if (serial !== searchSerial) return
    if (!resp) throw new Error(t('training_core.common.errors.httpClientMissing', 'HTTP 客户端未初始化'))
    items.value = resp.items
    total.value = resp.total
  } catch (error: unknown) {
    if (serial !== searchSerial) return
    items.value = []
    total.value = 0
    selectedRunIds.value = []
    searchError.value = trainingApiErrorMessage(error, t('training_core.runSearch.failed', '搜索失败，请检查搜索条件后重试'))
    showError(searchError.value)
  } finally {
    if (serial === searchSerial) loading.value = false
  }
}

async function runCompare() {
  if (selectedRunIds.value.length < 2) return
  compareLoading.value = true
  compareResult.value = null
  try {
    const resp = await apiCall<CompareResult>(
      c => c.post<CompareResult>(trainingEndpoints.runSearch.compare(props.projectId), {
        run_ids: selectedRunIds.value,
      }),
      { silent: true },
    )
    compareResult.value = resp || null
  } finally {
    compareLoading.value = false
  }
}

async function loadSavedViews() {
  const resp = await apiCall<SavedView[]>(
    c => c.get<SavedView[]>(trainingEndpoints.savedViews.list(props.projectId)),
    { silent: true },
  )
  savedViews.value = resp || []
}

const pendingCreates = new Map<string, { fingerprint: string; key: string; busy: boolean }>()

async function createOnce(url: string, payload: Record<string, unknown>): Promise<boolean> {
  const fingerprint = JSON.stringify(payload)
  const previous = pendingCreates.get(url)
  if (previous?.busy) return false
  const intent = previous?.fingerprint === fingerprint ? previous : { fingerprint, key: crypto.randomUUID(), busy: false }
  pendingCreates.set(url, intent)
  intent.busy = true
  try {
    const result = await apiCall(c => c.post(url, payload, { headers: { 'Idempotency-Key': intent.key } }), { silent: true })
    if (result === null) throw new Error(t('training_core.common.errors.httpClientMissing', 'HTTP 客户端未初始化'))
    pendingCreates.delete(url)
    return true
  } catch (error: unknown) {
    showError(trainingApiErrorMessage(error, t('training_core.runSearch.saveFailed', '保存失败，请重试')))
    return false
  } finally {
    intent.busy = false
  }
}

async function saveView() {
  if (!newViewName.value.trim()) return
  const saved = await createOnce(trainingEndpoints.savedViews.create(props.projectId), {
    name: newViewName.value,
    query_json: {
      mode: searchMode.value,
      query: query.value,
      structured_form: cloneStructuredForm(structuredForm.value, false),
      sort_by: 'created_at',
      sort_desc: true,
    },
    is_shared: newViewShared.value,
  })
  if (!saved) return
  newViewName.value = ''
  newViewShared.value = false
  await loadSavedViews()
}

async function deleteView(view: SavedView) {
  await apiCall(
    c => c.post(trainingEndpoints.savedViews.delete(view.id), {}),
  )
  await loadSavedViews()
}

async function loadComparisonSets() {
  const resp = await apiCall<ComparisonSet[]>(
    c => c.get<ComparisonSet[]>(trainingEndpoints.comparisonSets.list(props.projectId)),
    { silent: true },
  )
  comparisonSets.value = resp || []
}

async function createComparisonSet() {
  if (!newComparisonSetName.value.trim() || selectedRunIds.value.length < 2) return
  const saved = await createOnce(trainingEndpoints.comparisonSets.create(props.projectId), {
    name: newComparisonSetName.value,
    run_ids: selectedRunIds.value,
    metric_names: [],
    param_keys: [],
  })
  if (!saved) return
  newComparisonSetName.value = ''
  await loadComparisonSets()
}

async function updateComparisonSet(set: ComparisonSet) {
  if (selectedRunIds.value.length < 2) return
  await apiCall(c => c.post(trainingEndpoints.comparisonSets.update(set.id), {
    name: set.name,
    run_ids: selectedRunIds.value,
    metric_names: set.metric_names,
    param_keys: set.param_keys,
  }))
  await loadComparisonSets()
}

async function deleteComparisonSet(set: ComparisonSet) {
  await apiCall(c => c.post(trainingEndpoints.comparisonSets.delete(set.id), {}))
  await loadComparisonSets()
}

async function applyComparisonSet(set: ComparisonSet) {
  const detail = await apiCall<ComparisonSet>(
    c => c.get<ComparisonSet>(trainingEndpoints.comparisonSets.detail(set.id)),
    { silent: true },
  )
  const picked = detail || set
  selectedRunIds.value = [...picked.run_ids]
  showComparisonSets.value = false
  showCompare.value = selectedRunIds.value.length >= 2
}

async function loadRunCount() {
  visualizeLoading.value = true
  try {
    const resp = structuredMode.value
      ? await apiCall<SearchResult>(
          c => c.post<SearchResult>(trainingEndpoints.runSearch.structured(props.projectId), buildStructuredPayload(1, 0)),
          { silent: true },
        )
      : await apiCall<{ total: number }>(
          c => c.get<{ total: number }>(trainingEndpoints.runSearch.count(props.projectId, { query: query.value })),
          { silent: true },
        )
    runCount.value = Number(resp?.total || 0)
  } finally {
    visualizeLoading.value = false
  }
}

async function loadParallelCoordinates() {
  if (visualRunIds.value.length < 2) return
  visualizeLoading.value = true
  try {
    const resp = await apiCall<ParallelCoordinatesResult>(
      c => c.post<ParallelCoordinatesResult>(trainingEndpoints.runSearch.parallelCoordinates(props.projectId), {
        run_ids: visualRunIds.value,
        metric_aggregation: 'last',
      }),
      { silent: true },
    )
    parallelResult.value = resp || null
  } finally {
    visualizeLoading.value = false
  }
}

async function loadScatterPlot() {
  if (visualRunIds.value.length < 2) return
  visualizeLoading.value = true
  try {
    const body: Record<string, unknown> = {
      run_ids: visualRunIds.value,
      x_axis: visualizeForm.value.x_axis,
      y_axis: visualizeForm.value.y_axis,
      metric_aggregation: 'last',
    }
    if (visualizeForm.value.color_by.trim()) {
      body.color_by = visualizeForm.value.color_by.trim()
    }
    const resp = await apiCall<ScatterResult>(
      c => c.post<ScatterResult>(trainingEndpoints.runSearch.scatter(props.projectId), body),
      { silent: true },
    )
    scatterResult.value = resp || null
  } finally {
    visualizeLoading.value = false
  }
}

const parallelChartOption = computed<Record<string, unknown> | null>(() => {
  const result = parallelResult.value
  if (!result || result.dimensions.length < 2 || !result.points.length) return null
  const dims = result.dimensions.slice(0, 8)
  const parallelAxis = dims.map((dim, idx) => {
    const rawValues = result.points.map(point => point.values[dim.name]).filter(val => val !== null && val !== undefined && val !== '')
    const numeric = rawValues.length > 0 && rawValues.every(val => Number.isFinite(Number(val)))
    if (numeric) {
      return { dim: idx, name: dim.name, type: 'value', nameLocation: 'end' }
    }
    const categories = Array.from(new Set(rawValues.map(val => String(val))))
    return { dim: idx, name: dim.name, type: 'category', data: categories.length ? categories : ['-'] }
  })
  const data = result.points.map((point, index) => ({
    name: runDisplayName(point.run_name, index),
    value: dims.map((dim, idx) => {
      const raw = point.values[dim.name]
      if (raw === null || raw === undefined || raw === '') return null
      return parallelAxis[idx].type === 'value' ? Number(raw) : String(raw)
    }),
  }))
  return {
    animation: false,
    aria: { enabled: true },
    tooltip: { trigger: 'item', confine: true },
    parallel: { left: 48, right: 64, top: 36, bottom: 24 },
    parallelAxis,
    series: [{
      type: 'parallel',
      smooth: 0.15,
      lineStyle: { width: 2, opacity: 0.78 },
      data,
    }],
  }
})

const scatterChartOption = computed<Record<string, unknown> | null>(() => {
  const result = scatterResult.value
  if (!result || !result.points.length) return null
  const valid = result.points
    .map((point, index) => {
      const x = point.x === null || point.x === undefined || point.x === '' ? Number.NaN : Number(point.x)
      const y = point.y === null || point.y === undefined || point.y === '' ? Number.NaN : Number(point.y)
      if (!Number.isFinite(x) || !Number.isFinite(y)) return null
      return {
        name: runDisplayName(point.run_name, index),
        x,
        y,
        color: point.color === null || point.color === undefined || point.color === '' ? null : String(point.color),
      }
    })
    .filter((item): item is { name: string; x: number; y: number; color: string | null } => item !== null)
  if (!valid.length) return null
  const xLabel = result.x_axis.name
  const yLabel = result.y_axis.name
  const colorName = result.color_by?.name || ''
  const hasColor = Boolean(colorName && valid.some(item => item.color !== null))
  const allNumericColor = hasColor && valid.every(item => item.color !== null && Number.isFinite(Number(item.color)))
  if (hasColor && !allNumericColor) {
    const groups = new Map<string, Array<{ name: string; value: [number, number] }>>()
    for (const item of valid) {
      const groupKey = item.color ?? '-'
      const bucket = groups.get(groupKey) || []
      bucket.push({ name: item.name, value: [item.x, item.y] })
      groups.set(groupKey, bucket)
    }
    return {
      animation: false,
      aria: { enabled: true },
      grid: { top: 32, right: 48, bottom: 36, left: 48, containLabel: true },
      legend: { top: 0, type: 'scroll' },
      tooltip: { trigger: 'item', confine: true },
      xAxis: { type: 'value', name: xLabel, nameLocation: 'middle', nameGap: 24, scale: true },
      yAxis: { type: 'value', name: yLabel, scale: true },
      series: Array.from(groups.entries()).map(([groupName, points]) => ({
        name: groupName,
        type: 'scatter',
        symbolSize: 10,
        data: points,
      })),
    }
  }
  const colorValues = allNumericColor ? valid.map(item => Number(item.color)) : []
  const minColor = colorValues.length ? Math.min(...colorValues) : 0
  const maxColor = colorValues.length ? Math.max(...colorValues) : 1
  return {
    animation: false,
    aria: { enabled: true },
    grid: { top: 24, right: allNumericColor ? 84 : 48, bottom: 36, left: 48, containLabel: true },
    tooltip: { trigger: 'item', confine: true },
    xAxis: { type: 'value', name: xLabel, nameLocation: 'middle', nameGap: 24, scale: true },
    yAxis: { type: 'value', name: yLabel, scale: true },
    ...(allNumericColor ? {
      visualMap: {
        min: minColor,
        max: maxColor === minColor ? minColor + 1 : maxColor,
        dimension: 2,
        orient: 'vertical',
        right: 8,
        top: 'center',
        text: [colorName, ''],
      },
    } : {}),
    series: [{
      name: yLabel,
      type: 'scatter',
      symbolSize: 10,
      data: valid.map(item => ({
        name: item.name,
        value: allNumericColor ? [item.x, item.y, Number(item.color)] : [item.x, item.y],
      })),
    }],
  }
})

function applyView(view: SavedView) {
  searchMode.value = view.query?.mode || 'dsl'
  query.value = view.query?.query || ''
  if (view.query?.structured_form) {
    structuredForm.value = cloneStructuredForm(view.query.structured_form)
    if (activeAdvancedFilterCount.value > 0) {
      showAdvancedFilters.value = true
    }
  }
  showSavedViews.value = false
  offset.value = 0
  search()
}

function cloneStructuredForm(form: StructuredRunSearchForm, renewIds = true): StructuredRunSearchForm {
  const cloneFilter = (filter: StructuredFilterRow) => ({ ...filter, id: renewIds ? nextFilterId++ : filter.id })
  return {
    ...form,
    params: form.params.map(cloneFilter),
    metrics: form.metrics.map(cloneFilter),
    tags: form.tags.map(cloneFilter),
    datasetVersionIds: normalizeStringArray(form.datasetVersionIds),
    modelVersionIds: normalizeStringArray(form.modelVersionIds),
    registeredModelIds: normalizeStringArray(form.registeredModelIds),
    modelStages: [...form.modelStages],
  }
}

function viewSummary(view: SavedView): string {
  if (view.query?.mode === 'structured') {
    return t('training_core.runSearch.structuredMode', '结构化筛选')
  }
  return view.query?.query || t('training_core.runSearch.noQuery', '无搜索条件')
}

function openRun(_event: unknown, { item }: { item: RunItem }) {
  router.push(`/plugins/training-core/runs/${item.id}`)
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
    running: '运行中',
    finished: '已完成',
    failed: '失败',
    cancelled: '已取消',
    killed: '已终止',
  }
  return labels[status]
    ? t(`training_core.runList.statuses.${status}`, labels[status])
    : t('training_core.runList.statuses.unknown', '未知状态')
}

function formatTime(value?: string | null): string {
  if (!value) return ''
  try {
    return new Date(value).toLocaleString()
  } catch {
    return value
  }
}

function displayIdentity(run: RunDisplayIdentity): string {
  return formatRunDisplayName(run, t('training_core.runList.unnamed', '未命名记录'))
}

function runDisplayName(name: string | null | undefined, ordinal: number): string {
  const normalized = typeof name === 'string' ? name.trim() : ''
  return normalized || t('training_core.runSearch.unnamedRun', '未命名运行 {number}', { number: ordinal + 1 })
}

function runLabelById(runId: string, runs: CompareResult['runs']): string {
  const index = runs.findIndex(run => run.id === runId)
  return displayIdentity(runs[index] ?? { id: runId, name: '' })
}

function prevPage() {
  offset.value = Math.max(0, offset.value - pageSize)
  search()
}

function nextPage() {
  if (offset.value + pageSize < total.value) {
    offset.value += pageSize
    search()
  }
}

watch(showCompare, (val) => {
  if (val) runCompare()
})

watch(showSavedViews, (val) => {
  if (val) loadSavedViews()
})

watch(showComparisonSets, (val) => {
  if (val) loadComparisonSets()
})

watch(searchMode, () => {
  offset.value = 0
})

onMounted(() => {
  void Promise.all([search(), loadFilterOptions()])
})
</script>

<style scoped>

.training-run-search {
  min-width: 0;
  max-width: 100%;
}

.training-run-search__toolbar {
  min-width: 0;
  flex-wrap: wrap;
}

.training-run-search__toolbar h2 {
  min-width: 0;
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}

@media (max-width: 600px) {
  .training-run-search__toolbar {
    align-items: flex-start !important;
  }

  .training-run-search__toolbar h2 {
    flex: 1 1 100%;
  }

  .training-run-search__toolbar :deep(.v-spacer) {
    display: none;
  }

  .training-run-search__toolbar :deep(.v-btn) {
    flex: 0 1 auto;
    min-width: 0;
  }
}

</style>
