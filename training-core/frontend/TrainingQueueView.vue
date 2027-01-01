<template>
  <v-container fluid class="training-queue-view">
    <header class="training-queue-view__header">
      <div class="training-queue-view__header-copy">
        <div class="training-queue-view__breadcrumb">{{ t('training_core.queue.breadcrumb', '训练中心') }} / {{ t('training_core.queue.title', '调度队列') }}</div>
        <h1>{{ t('training_core.queue.title', '调度队列') }}</h1>
      </div>
      <v-btn color="default" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-refresh" :loading="loading" @click="load">
        {{ t('training_core.queue.actions.refresh', '刷新') }}
      </v-btn>
    </header>



    <section class="training-queue-view__summary">
      <article v-for="state in stateCards" :key="state.key" class="training-queue-view__metric" :class="`training-queue-view__metric--${state.key}`">
        <span class="training-queue-view__metric-icon" aria-hidden="true">
          <v-icon :icon="state.icon" size="20" />
        </span>
        <span class="training-queue-view__metric-label">{{ state.title }}</span>
        <strong>{{ summaryCounts[state.key] || 0 }}</strong>
      </article>
    </section>

    <section class="training-queue-view__filters" :aria-label="t('training_core.queue.filters.label', '队列筛选')">
      <v-text-field
        v-model.trim="searchQuery"
        class="training-queue-view__search"
        variant="outlined"
        density="compact"
        hide-details
        clearable
        prepend-inner-icon="mdi-magnify"
        :placeholder="t('training_core.queue.filters.search', '搜索任务入口点或项目')"
        :aria-label="t('training_core.queue.filters.search', '搜索任务入口点或项目')"
      />
      <v-btn
        class="training-queue-view__mobile-filter-toggle d-sm-none"
        variant="tonal"
        size="small"
        prepend-icon="mdi-filter-variant"
        :append-icon="mobileFiltersOpen ? 'mdi-chevron-up' : 'mdi-chevron-down'"
        @click="mobileFiltersOpen = !mobileFiltersOpen"
      >
        {{ mobileFiltersOpen ? t('training_core.queue.filters.close', '收起筛选') : t('training_core.queue.filters.open', '筛选') }}
      </v-btn>
      <div class="training-queue-view__filter-fields" :class="{ 'training-queue-view__filter-fields--collapsed': !mobileFiltersOpen }">
        <v-select
          v-model="projectFilter"
          :items="projectFilterOptions"
          item-title="title"
          item-value="value"
          variant="outlined"
          density="compact"
          hide-details
          :aria-label="t('training_core.queue.filters.project', '项目')"
        />
        <v-select
          v-model="stateFilter"
          :items="stateFilterOptions"
          item-title="title"
          item-value="value"
          variant="outlined"
          density="compact"
          hide-details
          :aria-label="t('training_core.queue.filters.state', '状态')"
        />
        <v-select
          v-model="priorityFilter"
          :items="priorityFilterOptions"
          item-title="title"
          item-value="value"
          variant="outlined"
          density="compact"
          hide-details
          :aria-label="t('training_core.queue.filters.priority', '优先级')"
        />
        <v-btn v-if="hasActiveFilters" color="default" variant="text" size="small" rounded="lg" prepend-icon="mdi-filter-off-outline" @click="clearFilters">
          {{ t('training_core.queue.actions.clearFilters', '清除筛选') }}
        </v-btn>
      </div>
    </section>

    <section class="training-queue-view__table-panel d-none d-sm-block">
      <v-data-table
        v-model:expanded="expandedEntryKeys"
        v-model:page="tablePage"
        v-model:items-per-page="itemsPerPage"
        class="training-queue-view__table sm-list-table--page"
        :items="presentedItems"
        :headers="headers"
        :loading="loading"
        :show-expand="false"
        :item-value="queueTableValue"
      >
        <template #[`item.job_id`]="{ item }">
          <div class="training-queue-view__job">
            <strong :title="queueJobTitle(item)">
              <RouterLink v-if="canOpenJobDetail(item)" :to="jobDetailPath(item)" class="training-queue-view__job-link" @click.stop @keydown.enter.stop>{{ queueJobTitle(item) }}</RouterLink>
              <template v-else>{{ queueJobTitle(item) }}</template>
            </strong>
            <v-tooltip
              v-if="canOpenJobDetail(item) && item.entrypoint && item.entrypoint !== queueJobTitle(item)"
              :text="item.entrypoint"
              location="top"
              :open-on-focus="true"
              :open-on-click="true"
              :max-width="720"
              content-class="training-queue-view__command-tooltip"
            >
              <template #activator="{ props }">
                <span v-bind="props" tabindex="0" class="training-queue-view__command text-caption text-medium-emphasis">{{ item.entrypoint }}</span>
              </template>
            </v-tooltip>
          </div>
        </template>
        <template #[`item.state`]="{ item }">
          <v-chip size="small" :color="stateColor(displayPhase(item))" variant="tonal" :prepend-icon="stateIcon(displayPhase(item))">{{ stateLabel(displayPhase(item)) }}</v-chip>
        </template>
        <template #[`item.project`]="{ item }">
          <span class="training-queue-view__project" :title="queueProjectLabel(item)">{{ queueProjectLabel(item) }}</span>
        </template>
        <template #[`item.gpu_request`]="{ item }">
          <span class="training-queue-view__gpu-request">{{ formatGpuRequest(item.gpu_request) || emptyText }}</span>
        </template>
        <template #[`item.queue_position`]="{ item }">
          {{ item.queue_position || emptyText }}
        </template>
        <template #[`item.wait_seconds`]="{ item }">
          <div class="training-queue-view__wait-value">{{ formatDuration(item.wait_seconds) }}</div>
          <div v-if="item.estimated_wait_seconds !== null && item.estimated_wait_seconds !== undefined" class="training-queue-view__wait-value text-caption text-medium-emphasis">{{ t('training_core.queue.labels.estimated', '预计') }} {{ formatDuration(item.estimated_wait_seconds) }}</div>
        </template>
        <template #[`item.estimated_wait_seconds`]="{ item }">
          <span class="training-queue-view__wait-value">{{ formatDuration(item.estimated_wait_seconds) }}</span>
        </template>
        <template #[`item.unscheduled_reason`]="{ item }">
          <span class="training-queue-view__reason" :title="queueReason(item) || undefined">{{ queueReason(item) || emptyText }}</span>
        </template>
        <template #[`item.submitted_at_ts`]="{ item }">
          {{ formatTime(item.submitted_at_ts) }}
        </template>
        <template #[`item.priority`]="{ item }">
          <span class="training-queue-view__priority">{{ formatJobPriority(item.priority, t, emptyText) }}</span>
        </template>
        <template #[`item.actions`]="{ item }">
          <div class="training-queue-view__row-actions">
            <v-btn
              v-if="canOpenJobDetail(item)"
              size="small"
              variant="text"
              prepend-icon="mdi-chevron-right"
              :aria-label="t('training_core.queue.actions.viewDetailAria', '查看队列条目详情')"
              :title="t('training_core.queue.actions.viewDetailAria', '查看队列条目详情')"
              @click="selectEntry(item)"
            >
              {{ t('training_core.queue.actions.viewDetail', '查看') }}
            </v-btn>
          </div>
        </template>
        <template #expanded-row="{ columns, item }">
          <tr v-if="canOpenJobDetail(item)" class="training-queue-view__tablet-expanded-row">
            <td :colspan="columns.length">
              <div class="training-queue-view__tablet-detail">
                <section>
                  <h3>{{ t('training_core.queue.detail.scheduling', '调度说明') }}</h3>
                  <code v-if="item.entrypoint" class="training-queue-view__detail-command" @click.stop @keydown.enter.stop>{{ item.entrypoint }}</code>
                  <p>{{ queueReason(item) || t('training_core.queue.detail.noReason', '暂无调度说明') }}</p>
                  <dl class="training-queue-view__detail-fields">
                    <div><dt>{{ t('training_core.queue.headers.position', '位置') }}</dt><dd>{{ item.queue_position || emptyText }}</dd></div>
                    <div><dt>{{ t('training_core.queue.headers.wait', '等待时长') }}</dt><dd>{{ formatDuration(item.wait_seconds) }}</dd></div>
                    <div><dt>{{ t('training_core.queue.headers.attempts', '尝试') }}</dt><dd>{{ item.attempts ?? emptyText }}</dd></div>
                    <div><dt>{{ t('training_core.queue.headers.submittedAt', '提交时间') }}</dt><dd>{{ formatTime(item.submitted_at_ts) }}</dd></div>
                  </dl>
                </section>
                <section>
                  <h3>{{ t('training_core.queue.detail.events', '事件轨迹') }}</h3>
                  <div v-if="sameQueueEntry(selectedEntry || item, item) && selectedTimelineItems.length" class="training-queue-view__detail-events">
                    <div v-for="event in selectedTimelineItems" :key="`${event.phase}-${event.started_at || ''}-${event.event_type || ''}`" class="training-queue-view__detail-event">
                      <span class="training-queue-view__event-dot" :class="`training-queue-view__event-dot--${timelineColor(event.status)}`" aria-hidden="true" />
                      <div>
                        <strong>{{ event.label || event.phase || t('training_core.queue.detail.event', '队列事件') }}</strong>
                        <div class="text-caption text-medium-emphasis">{{ formatTime(event.started_at) }} · {{ timelineStatusLabel(event.status) }}</div>
                      </div>
                    </div>
                  </div>
                  <div v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.queue.detail.noEvents', '暂无可用事件') }}</div>
                </section>
                <section>
                  <h3>{{ t('training_core.queue.detail.resources', '资源请求') }}</h3>
                  <dl class="training-queue-view__detail-fields">
                    <div><dt>{{ t('training_core.queue.detail.gpu', '请求 GPU') }}</dt><dd>{{ sameQueueEntry(selectedEntry || item, item) ? (selectedGpuRequest || formatGpuRequest(item.gpu_request) || emptyText) : (formatGpuRequest(item.gpu_request) || emptyText) }}</dd></div>
                    <div><dt>{{ t('training_core.queue.detail.nodes', '已分配节点') }}</dt><dd>{{ sameQueueEntry(selectedEntry || item, item) ? selectedNodeSummary : emptyText }}</dd></div>
                  </dl>
                </section>
                <v-alert v-if="capacityError" type="warning" variant="tonal" density="compact" class="mb-3" @click.stop>
                  <div class="d-flex align-center justify-space-between ga-2 flex-wrap">
                    <span>{{ capacityError }}</span>
                    <v-btn variant="text" color="warning" size="small" :loading="capacityLoading" @click.stop="retryCapacity">
                      {{ t('training_core.queue.actions.retry', '重试') }}
                    </v-btn>
                  </div>
                </v-alert>
                <section v-else-if="capacityItems !== null">
                  <h3>{{ t('training_core.queue.detail.visibleCapacity', '可见 GPU 容量') }}</h3>
                  <div v-if="capacityItems.length" class="training-queue-view__capacity-list">
                    <div v-for="pool in capacityItems" :key="pool.key" class="training-queue-view__capacity-item">
                      <div class="d-flex justify-space-between ga-2"><strong>{{ capacityLabel(pool) }}</strong><span class="text-caption">{{ pool.idle_capacity }} / {{ pool.total_capacity }}</span></div>
                      <v-progress-linear :model-value="capacityPercent(pool)" color="primary" height="5" rounded />
                    </div>
                  </div>
                  <div v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.queue.detail.noPools', '暂无可见资源池') }}</div>
                </section>
                <QueueJobLiveDetails
                  v-if="tabletViewport && !mobileViewport && selectedEntry && sameQueueEntry(selectedEntry, item) && selectedEntry && canOpenJobDetail(selectedEntry) && canManageQueue"
                  :key="String(selectedEntry.job_id)"
                  :job-id="String(selectedEntry.job_id)"
                  :job-state="selectedJob?.state || selectedEntry.state"
                  :execution-phase="selectedEntry.execution_phase || selectedJob?.execution_phase"
                  :compute-released="selectedEntry.compute_released === true"
                  :cpu-only="selectedEntry.gpu_request?.kind === 'cpu' || selectedEntry.gpu_request?.vendor === 'cpu'"
                  :authorized="canOpenJobDetail(selectedEntry) && canManageQueue"
                  @access-denied="onLiveDetailsDenied"
                  @click.stop @keydown.enter.stop
                />
                <div v-if="canManageQueue && canMutateQueueEntry(item)" class="training-queue-view__tablet-detail-actions">
                  <v-btn v-if="canAdjustQueuePriority(item)" variant="outlined" prepend-icon="mdi-arrow-up-down" @click.stop="adjustPriority(item)">{{ t('training_core.queue.actions.priority', '调整优先级') }}</v-btn>
                  <v-btn variant="outlined" prepend-icon="mdi-reload" @click.stop="requeue(item)">{{ t('training_core.queue.actions.requeue', '重入队') }}</v-btn>
                  <v-btn color="error" variant="outlined" prepend-icon="mdi-cancel" @click.stop="cancelEntry(item)">{{ t('training_core.queue.actions.cancel', '取消排队') }}</v-btn>
                </div>
              </div>
            </td>
          </tr>
        </template>
        <template #no-data>
          <TrainingLoadState
            v-if="!loading && errorMessage"
            :title="errorMessage"
            :retry-label="t('training_core.queue.actions.retry', '重试')"
            :loading="loading"
            @retry="load"
          />
          <div v-else-if="!loading" class="training-queue-view__empty-state">
            <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-training-jobs'" :width="128" />
            <strong>{{ hasActiveFilters ? t('training_core.queue.emptyFiltered', '没有符合当前筛选条件的队列条目') : t('training_core.queue.empty', '暂无调度队列条目') }}</strong>
            <p>{{ hasActiveFilters ? t('training_core.queue.emptyFilteredHint', '尝试放宽搜索关键字或重置筛选条件') : t('training_core.queue.emptyHint', '提交训练任务后，等待调度的任务将在此处按优先级实时排队展示') }}</p>
            <v-btn v-if="hasActiveFilters" size="small" variant="tonal" rounded="lg" class="mt-1" @click="clearFilters">
              {{ t('training_core.queue.actions.clearFilters', '清除筛选') }}
            </v-btn>
          </div>
        </template>
      </v-data-table>
    </section>

    <section class="training-queue-view__mobile-list d-sm-none" aria-live="polite">
      <div v-if="presentedItems.length" class="training-queue-view__mobile-items">
        <v-card
          v-for="(item, index) in presentedItems"
          :key="queueEntryKey(item, index)"
          variant="outlined"
          class="training-queue-view__mobile-card"
          :class="{ 'training-queue-view__mobile-card--selected': selectedEntry !== null && sameQueueEntry(selectedEntry, item) }"
          :role="canOpenJobDetail(item) ? 'button' : undefined"
          :tabindex="canOpenJobDetail(item) ? 0 : undefined"
          :aria-expanded="canOpenJobDetail(item) ? selectedEntry !== null && sameQueueEntry(selectedEntry, item) : undefined"
          :aria-label="queueJobTitle(item)"
          @click="toggleEntry(item)"
          @keydown.enter="toggleEntry(item)"
        >
          <v-card-title class="training-queue-view__mobile-card-title">
            <div class="training-queue-view__mobile-card-identity">
              <span v-if="item.queue_position" class="training-queue-view__mobile-rank">#{{ item.queue_position }}</span>
              <div class="training-queue-view__mobile-card-copy">
                <RouterLink v-if="canOpenJobDetail(item)" :to="jobDetailPath(item)" class="training-queue-view__mobile-job training-queue-view__job-link" @click.stop @keydown.enter.stop>{{ queueJobTitle(item) }}</RouterLink>
                <span v-else class="training-queue-view__mobile-job">{{ queueJobTitle(item) }}</span>
                <span v-if="canOpenJobDetail(item) && item.entrypoint && item.entrypoint !== queueJobTitle(item)" class="training-queue-view__command text-caption text-medium-emphasis">{{ item.entrypoint }}</span>
                <span v-if="queueProjectLabel(item) !== emptyText" class="training-queue-view__mobile-project">{{ queueProjectLabel(item) }}</span>
              </div>
            </div>
            <div class="d-flex align-center ga-2">
              <v-chip size="small" :color="stateColor(displayPhase(item))" variant="tonal">{{ stateLabel(displayPhase(item)) }}</v-chip>
              <span v-if="item.priority !== null && item.priority !== undefined" class="training-queue-view__priority-badge">{{ formatJobPriority(item.priority, t, emptyText) }}</span>
              <v-icon v-if="canOpenJobDetail(item)" :icon="selectedEntry !== null && sameQueueEntry(selectedEntry, item) ? 'mdi-chevron-up' : 'mdi-chevron-down'" aria-hidden="true" />
            </div>
          </v-card-title>
          <v-card-text class="training-queue-view__mobile-card-text">
            <div class="training-queue-view__mobile-card-summary">
              <span>{{ formatGpuRequest(item.gpu_request) || emptyText }}</span>
              <span>{{ formatDuration(item.wait_seconds) }}</span>
            </div>
            <div class="training-queue-view__mobile-card-meta">
              <span>{{ queueReason(item) || t('training_core.queue.detail.noReason', '暂无调度说明') }}</span>
              <span v-if="item.estimated_wait_seconds !== null && item.estimated_wait_seconds !== undefined">{{ t('training_core.queue.labels.estimated', '预计') }} {{ formatDuration(item.estimated_wait_seconds) }}</span>
            </div>

            <section v-if="canOpenJobDetail(item) && selectedEntry !== null && sameQueueEntry(selectedEntry, item)" class="training-queue-view__mobile-inline-detail">
              <v-progress-linear v-if="detailLoading" indeterminate color="primary" class="mb-3" />
              <v-alert v-if="detailError" type="warning" variant="tonal" density="compact" class="mb-3">
                {{ detailError }}
              </v-alert>
              <section class="training-queue-view__mobile-inline-section">
                <h3>{{ t('training_core.queue.detail.scheduling', '调度说明') }}</h3>
                <code v-if="item.entrypoint" class="training-queue-view__detail-command" @click.stop @keydown.enter.stop>{{ item.entrypoint }}</code>
                <p>{{ queueReason(item) || t('training_core.queue.detail.noReason', '暂无调度说明') }}</p>
                <dl class="training-queue-view__mobile-inline-fields">
                  <div><dt>{{ t('training_core.queue.headers.position', '位置') }}</dt><dd>{{ item.queue_position || emptyText }}</dd></div>
                  <div><dt>{{ t('training_core.queue.headers.wait', '等待时长') }}</dt><dd>{{ formatDuration(item.wait_seconds) }}</dd></div>
                  <div><dt>{{ t('training_core.queue.headers.attempts', '尝试') }}</dt><dd>{{ item.attempts ?? emptyText }}</dd></div>
                  <div><dt>{{ t('training_core.queue.headers.submittedAt', '提交时间') }}</dt><dd>{{ formatTime(item.submitted_at_ts) }}</dd></div>
                </dl>
              </section>
              <section class="training-queue-view__mobile-inline-section">
                <h3>{{ t('training_core.queue.detail.resources', '资源请求') }}</h3>
                <dl class="training-queue-view__mobile-inline-fields">
                  <div><dt>{{ t('training_core.queue.detail.gpu', '请求 GPU') }}</dt><dd>{{ selectedGpuRequest || formatGpuRequest(item.gpu_request) || emptyText }}</dd></div>
                  <div><dt>{{ t('training_core.queue.detail.nodes', '已分配节点') }}</dt><dd>{{ selectedNodeSummary }}</dd></div>
                </dl>
                <v-alert v-if="capacityError" type="warning" variant="tonal" density="compact" class="mt-3" @click.stop>
                  <div class="d-flex align-center justify-space-between ga-2 flex-wrap">
                    <span>{{ capacityError }}</span>
                    <v-btn variant="text" color="warning" size="small" :loading="capacityLoading" @click.stop="retryCapacity">
                      {{ t('training_core.queue.actions.retry', '重试') }}
                    </v-btn>
                  </div>
                </v-alert>
              </section>
              <section class="training-queue-view__mobile-inline-section">
                <h3>{{ t('training_core.queue.detail.events', '事件轨迹') }}</h3>
                <div v-if="selectedTimelineItems.length" class="training-queue-view__detail-events">
                  <div v-for="event in selectedTimelineItems" :key="`${event.phase}-${event.started_at || ''}-${event.event_type || ''}`" class="training-queue-view__detail-event">
                    <span class="training-queue-view__event-dot" :class="`training-queue-view__event-dot--${timelineColor(event.status)}`" aria-hidden="true" />
                    <div>
                      <strong>{{ event.label || event.phase || t('training_core.queue.detail.event', '队列事件') }}</strong>
                      <div class="text-caption text-medium-emphasis">{{ formatTime(event.started_at) }} · {{ timelineStatusLabel(event.status) }}</div>
                    </div>
                  </div>
                </div>
                <div v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.queue.detail.noEvents', '暂无可用事件') }}</div>
              </section>
              <QueueJobLiveDetails
                  v-if="mobileViewport && selectedEntry && sameQueueEntry(selectedEntry, item) && selectedEntry && canOpenJobDetail(selectedEntry) && canManageQueue"
                  :key="String(selectedEntry.job_id)"
                  :job-id="String(selectedEntry.job_id)"
                  :job-state="selectedJob?.state || selectedEntry.state"
                  :execution-phase="selectedEntry.execution_phase || selectedJob?.execution_phase"
                  :compute-released="selectedEntry.compute_released === true"
                  :cpu-only="selectedEntry.gpu_request?.kind === 'cpu' || selectedEntry.gpu_request?.vendor === 'cpu'"
                  :authorized="canOpenJobDetail(selectedEntry) && canManageQueue"
                  @access-denied="onLiveDetailsDenied"
                  @click.stop @keydown.enter.stop
                />
                <div v-if="canManageQueue && canMutateQueueEntry(item)" class="training-queue-view__mobile-inline-actions">
                <v-btn v-if="canAdjustQueuePriority(item)" variant="outlined" prepend-icon="mdi-arrow-up-down" @click.stop="adjustPriority(item)">
                  {{ t('training_core.queue.actions.priority', '调整优先级') }}
                </v-btn>
                <v-btn variant="outlined" prepend-icon="mdi-reload" @click.stop="requeue(item)">
                  {{ t('training_core.queue.actions.requeue', '重入队') }}
                </v-btn>
                <v-btn color="error" variant="outlined" prepend-icon="mdi-cancel" @click.stop="cancelEntry(item)">
                  {{ t('training_core.queue.actions.cancel', '取消排队') }}
                </v-btn>
              </div>
            </section>
          </v-card-text>
        </v-card>
      </div>
      <TrainingLoadState
        v-else-if="!loading && errorMessage"
        surface
        compact
        :title="errorMessage"
        :retry-label="t('training_core.queue.actions.retry', '重试')"
        :loading="loading"
        @retry="load"
      />
      <v-card v-else-if="!loading" variant="outlined" class="training-queue-view__mobile-empty">
        <v-card-text class="text-center text-medium-emphasis">
          <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-training-jobs'" :width="128" class="mb-2" />
          {{ hasActiveFilters ? t('training_core.queue.emptyFiltered', '没有符合当前筛选条件的队列条目') : t('training_core.queue.empty', '暂无调度队列条目') }}
        </v-card-text>
      </v-card>
    </section>

    <v-navigation-drawer v-if="selectedEntry && canOpenJobDetail(selectedEntry)" v-model="detailOpen" location="right" temporary width="340" class="training-queue-view__detail-drawer">
      <div class="training-queue-view__detail-header">
        <div class="training-queue-view__detail-heading">
          <strong>{{ selectedEntry ? queueJobTitle(selectedEntry) : t('training_core.queue.jobFallback', '未命名训练任务') }}</strong>
        </div>
        <v-btn icon="mdi-close" variant="text" :aria-label="t('training_core.queue.actions.closeDetail', '关闭详情')" @click="closeSelection" />
      </div>
      <v-divider />
      <div v-if="selectedEntry" class="training-queue-view__detail-body">
        <div class="training-queue-view__detail-status">
          <v-chip size="small" :color="stateColor(displayPhase(selectedEntry))" variant="tonal" :prepend-icon="stateIcon(displayPhase(selectedEntry))">{{ stateLabel(displayPhase(selectedEntry)) }}</v-chip>
          <span v-if="selectedEntry.priority !== null && selectedEntry.priority !== undefined" class="training-queue-view__priority-badge">{{ formatJobPriority(selectedEntry.priority, t, emptyText) }}</span>
        </div>

        <v-progress-linear v-if="detailLoading" indeterminate color="primary" class="mb-4" />
        <v-alert v-if="detailError" type="warning" variant="tonal" density="compact" class="mb-4">
          {{ detailError }}
        </v-alert>

        <section class="training-queue-view__detail-section">
          <h3>{{ t('training_core.queue.detail.scheduling', '调度说明') }}</h3>
          <code v-if="selectedEntry.entrypoint" class="training-queue-view__detail-command" @click.stop @keydown.enter.stop>{{ selectedEntry.entrypoint }}</code>
          <p>{{ queueReason(selectedEntry) || t('training_core.queue.detail.noReason', '暂无调度说明') }}</p>
          <dl class="training-queue-view__detail-fields">
            <div><dt>{{ t('training_core.queue.headers.position', '位置') }}</dt><dd>{{ selectedEntry.queue_position || emptyText }}</dd></div>
            <div><dt>{{ t('training_core.queue.headers.wait', '等待时长') }}</dt><dd>{{ formatDuration(selectedEntry.wait_seconds) }}</dd></div>
            <div><dt>{{ t('training_core.queue.headers.attempts', '尝试') }}</dt><dd>{{ selectedEntry.attempts ?? emptyText }}</dd></div>
            <div><dt>{{ t('training_core.queue.headers.submittedAt', '提交时间') }}</dt><dd>{{ formatTime(selectedEntry.submitted_at_ts) }}</dd></div>
          </dl>
        </section>

        <section class="training-queue-view__detail-section">
          <h3>{{ t('training_core.queue.detail.resources', '资源请求') }}</h3>
          <dl class="training-queue-view__detail-fields">
            <div><dt>{{ t('training_core.queue.detail.gpu', '请求 GPU') }}</dt><dd>{{ selectedGpuRequest || emptyText }}</dd></div>
            <div><dt>{{ t('training_core.queue.detail.nodes', '已分配节点') }}</dt><dd>{{ selectedNodeSummary }}</dd></div>
          </dl>
        </section>

        <v-alert v-if="capacityError" type="warning" variant="tonal" density="compact" class="mb-4">
          <div class="d-flex align-center justify-space-between ga-2 flex-wrap">
            <span>{{ capacityError }}</span>
            <v-btn variant="text" color="warning" size="small" :loading="capacityLoading" @click="retryCapacity">
              {{ t('training_core.queue.actions.retry', '重试') }}
            </v-btn>
          </div>
        </v-alert>
        <section v-else-if="capacityItems !== null" class="training-queue-view__detail-section">
          <h3>{{ t('training_core.queue.detail.visibleCapacity', '可见 GPU 容量') }}</h3>
          <div v-if="capacityItems.length" class="training-queue-view__capacity-list">
            <div v-for="pool in capacityItems" :key="pool.key" class="training-queue-view__capacity-item">
              <div class="d-flex justify-space-between ga-2">
                <strong>{{ capacityLabel(pool) }}</strong>
                <span class="text-caption">{{ pool.idle_capacity }} / {{ pool.total_capacity }}</span>
              </div>
              <v-progress-linear :model-value="capacityPercent(pool)" color="primary" height="5" rounded />
              <span class="text-caption text-medium-emphasis">{{ t('training_core.queue.detail.capacityLegend', '空闲 / 总数') }}</span>
            </div>
          </div>
          <div v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.queue.detail.noPools', '暂无可见资源池') }}</div>
        </section>
        <v-progress-linear v-else-if="capacityLoading" indeterminate color="primary" class="mb-4" />

        <section class="training-queue-view__detail-section">
          <h3>{{ t('training_core.queue.detail.events', '事件轨迹') }}</h3>
          <div v-if="selectedTimelineItems.length" class="training-queue-view__detail-events">
            <div v-for="event in selectedTimelineItems" :key="`${event.phase}-${event.started_at || ''}-${event.event_type || ''}`" class="training-queue-view__detail-event">
              <span class="training-queue-view__event-dot" :class="`training-queue-view__event-dot--${timelineColor(event.status)}`" aria-hidden="true" />
              <div>
                <strong>{{ event.label || event.phase || t('training_core.queue.detail.event', '队列事件') }}</strong>
                <div class="text-caption text-medium-emphasis">{{ formatTime(event.started_at) }} · {{ timelineStatusLabel(event.status) }}</div>
              </div>
            </div>
          </div>
          <div v-else class="text-body-2 text-medium-emphasis">{{ t('training_core.queue.detail.noEvents', '暂无可用事件') }}</div>
        </section>

        <QueueJobLiveDetails
                  v-if="!mobileViewport && !tabletViewport && detailOpen && selectedEntry && canOpenJobDetail(selectedEntry) && canManageQueue"
                  :key="String(selectedEntry.job_id)"
                  :job-id="String(selectedEntry.job_id)"
                  :job-state="selectedJob?.state || selectedEntry.state"
                  :execution-phase="selectedEntry.execution_phase || selectedJob?.execution_phase"
                  :compute-released="selectedEntry.compute_released === true"
                  :cpu-only="selectedEntry.gpu_request?.kind === 'cpu' || selectedEntry.gpu_request?.vendor === 'cpu'"
                  :authorized="canOpenJobDetail(selectedEntry) && canManageQueue"
                  @access-denied="onLiveDetailsDenied"
                  @click.stop @keydown.enter.stop
                />
                <div class="training-queue-view__detail-actions">
          <v-btn v-if="canManageQueue && canAdjustQueuePriority(selectedEntry)" block variant="outlined" prepend-icon="mdi-arrow-up-down" @click="adjustPriority(selectedEntry)">
            {{ t('training_core.queue.actions.priority', '调整优先级') }}
          </v-btn>
          <v-btn v-if="canManageQueue && canMutateQueueEntry(selectedEntry)" block variant="outlined" prepend-icon="mdi-reload" @click="requeue(selectedEntry)">
            {{ t('training_core.queue.actions.requeue', '重入队') }}
          </v-btn>
          <v-btn v-if="canManageQueue && canMutateQueueEntry(selectedEntry)" block color="error" variant="outlined" prepend-icon="mdi-cancel" @click="cancelEntry(selectedEntry)">
            {{ t('training_core.queue.actions.cancel', '取消排队') }}
          </v-btn>
        </div>
      </div>
    </v-navigation-drawer>

    <v-dialog v-model="actionDialog" max-width="480">
      <v-card>
        <v-card-title>{{ actionDialogTitle }}</v-card-title>
        <v-card-text>
          <template v-if="actionEntry">
            <p class="text-body-2 mb-3">
              {{ actionDialogDescription }}
            </p>
            <v-text-field
              v-if="pendingAction === 'priority'"
              v-model.number="pendingPriority"
              min="-1000"
              max="1000"
              type="number"
              step="1"
              :label="t('training_core.queue.fields.priority', '优先级')"
              :error-messages="priorityError"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              required
              autofocus
            />
            <v-alert
              v-else-if="pendingAction === 'cancel'"
              type="warning"
              variant="tonal"
              density="compact"
            >
              {{ t('training_core.queue.confirm.cancel_warning', '取消后任务不会继续参与调度。') }}
            </v-alert>
          </template>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn :disabled="actionSubmitting" @click="closeActionDialog">
            {{ t('training_core.common.actions.cancel', '取消') }}
          </v-btn>
          <v-btn
            :color="pendingAction === 'cancel' ? 'error' : 'primary'"
            :loading="actionSubmitting"
            @click="confirmAction"
          >
            {{ actionConfirmLabel }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { useTrainingApi, trainingApiErrorStatus } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { useTrainingRealtimeStream } from './composables/useTrainingRealtimeStream.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { formatQueueGpuRequest, parseQueueCapacity, parseQueueGpuRequest, type QueueCapacityItem, type QueueGpuRequest } from './composables/queueGpuPresentation.ts'
import { formatJobPriority } from './utils/jobPriority.ts'
import TrainingLoadState from './components/TrainingLoadState.vue'
import QueueJobLiveDetails from './components/QueueJobLiveDetails.vue'

type QueueStateKey = 'waiting' | 'allocating' | 'ready' | 'dispatched'
type PriorityFilter = 'all' | 'positive' | 'zero' | 'negative'

interface QueueEntryItem {
  entry_id?: string | number | null
  job_id: string | number
  can_open_job_detail?: boolean
  job_name?: string | null
  display_name?: string | null
  project_name?: string | null
  experiment_name?: string | null
  entrypoint?: string | null
  gpu_request?: QueueGpuRequest | null
  state: QueueStateKey | string
  execution_phase?: string | null
  compute_released?: boolean
  queue_position?: number | string | null
  priority?: number | string | null
  wait_seconds?: number | string | null
  estimated_wait_seconds?: number | string | null
  unscheduled_reason?: string | null
  last_error?: string | null
  attempts?: number | string | null
  submitted_at_ts?: number | string | null
}

interface QueueSnapshotResponse {
  list?: QueueEntryItem[]
  counts_by_state?: Record<string, number>
  total?: number
}

interface QueuePriorityPayload {
  priority: number
}

interface QueueAssignedNode {
  uuid?: string | null
  name?: string | null
  online?: boolean
}

interface QueueJobDetailItem {
  id?: string | null
  state?: string | null
  execution_phase?: string | null
  compute_released?: boolean
  priority?: number | string | null
  entrypoint?: string | null
  gpu_request?: QueueGpuRequest | null
  assigned_node_uuids?: string[]
  assigned_nodes?: QueueAssignedNode[]
}

interface QueueTimelineItem {
  phase?: string | null
  label?: string | null
  event_type?: string | null
  status?: string | null
  started_at?: string | number | null
}

interface QueueTimelineResponse {
  timeline?: QueueTimelineItem[]
}

interface QueueStateFilterOption {
  title: string
  value: string
}

interface QueuePriorityFilterOption {
  title: string
  value: PriorityFilter
}

const { apiCall, hasPermission, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()
const loading = ref(false)
const errorMessage = ref('')
const items = ref<QueueEntryItem[]>([])
const counts = ref<Record<string, number>>({})
const total = ref(0)
const searchQuery = ref('')
const projectFilter = ref('all')
const stateFilter = ref('all')
const priorityFilter = ref<PriorityFilter>('all')
const mobileFiltersOpen = ref(false)
const actionDialog = ref(false)
const selectedEntry = ref<QueueEntryItem | null>(null)
const expandedEntryKeys = ref<string[]>([])
const tablePage = ref(1)
const itemsPerPage = ref(10)
let queueController: AbortController | null = null
let detailController: AbortController | null = null
let capacityController: AbortController | null = null
let destroyed = false
let refreshPending = false
let refreshTimer: ReturnType<typeof setTimeout> | null = null
let fallbackTimer: ReturnType<typeof setInterval> | null = null
const detailRetained = ref(false)
const actionEntry = ref<QueueEntryItem | null>(null)
const detailOpen = ref(false)
const detailLoading = ref(false)
const detailError = ref('')
const selectedJob = ref<QueueJobDetailItem | null>(null)
const selectedTimeline = ref<QueueTimelineResponse | null>(null)
const capacityItems = ref<QueueCapacityItem[] | null>(null)
const capacityLoading = ref(false)
const capacityLoaded = ref(false)
const capacityError = ref('')
const detailRequestId = ref(0)
const compactViewport = ref(false)
const tabletViewport = ref(false)
// Vuetify 默认 sm 断点为 600px：表格面板 d-none d-sm-block 即 <600px 只渲染移动卡片，
// 600–959px 已渲染 10 列表格。移动卡段的详情走卡片内展开，不需要右侧抽屉。
const mobileViewport = ref(false)
let compactViewportQuery: MediaQueryList | null = null
let tabletViewportQuery: MediaQueryList | null = null
let mobileViewportQuery: MediaQueryList | null = null
const pendingAction = ref<'priority' | 'requeue' | 'cancel' | null>(null)
const pendingPriority = ref(0)
const priorityError = ref('')
const actionSubmitting = ref(false)
const emptyText = computed(() => t('training_core.common.empty', '-'))

function displayPhase(item: QueueEntryItem): string {
  const phase = item.execution_phase
  if (phase) return phase
  const fallback: Record<string, string> = { waiting: 'queued', allocating: 'scheduling', ready: 'initializing', dispatched: 'initializing' }
  return fallback[item.state] || 'queued'
}
const summaryCounts = computed<Record<string, number>>(() => ({
  waiting: items.value.filter(item => displayPhase(item) === 'queued').length,
  preparing: items.value.filter(item => ['scheduling', 'initializing'].includes(displayPhase(item))).length,
  running: items.value.filter(item => displayPhase(item) === 'running').length,
  finalizing: items.value.filter(item => displayPhase(item) === 'finalizing').length,
  attention: items.value.filter(isAttentionItem).length,
}))
const stateCards = computed(() => [
  { title: t('training_core.queue.summary.waiting', '等待中'), key: 'waiting', icon: 'mdi-timer-sand' },
  { title: t('training_core.queue.summary.schedulingInitializing', '调度 / 初始化'), key: 'preparing', icon: 'mdi-clock-outline' },
  { title: t('training_core.queue.summary.running', '运行中'), key: 'running', icon: 'mdi-play-circle-outline' },
  { title: t('training_core.jobStates.finalizing', '收尾中'), key: 'finalizing', icon: 'mdi-progress-check' },
  { title: t('training_core.queue.summary.attention', '需关注'), key: 'attention', icon: 'mdi-flag-outline' },
])
const stateFilterOptions = computed<QueueStateFilterOption[]>(() => [
  { title: t('training_core.queue.filters.allStates', '全部状态'), value: 'all' },
  ...['queued', 'scheduling', 'initializing', 'running', 'finalizing', 'artifact_collection_paused'].map(value => ({ title: stateLabel(value), value })),
])
const projectFilterOptions = computed<QueueStateFilterOption[]>(() => {
  const projects = new Set(
    items.value
      .map(item => item.project_name?.trim())
      .filter((value): value is string => Boolean(value)),
  )
  return [
    { title: t('training_core.queue.filters.allProjects', '全部项目'), value: 'all' },
    ...Array.from(projects).sort((left, right) => left.localeCompare(right)).map(value => ({ title: value, value })),
  ]
})
const priorityFilterOptions = computed<QueuePriorityFilterOption[]>(() => [
  { title: t('training_core.queue.filters.allPriorities', '全部优先级'), value: 'all' },
  { title: t('training_core.queue.filters.positivePriority', '高于 0'), value: 'positive' },
  { title: t('training_core.queue.filters.zeroPriority', '等于 0'), value: 'zero' },
  { title: t('training_core.queue.filters.negativePriority', '低于 0'), value: 'negative' },
])
const headers = computed(() => {
  const allHeaders = [
  { title: t('training_core.queue.headers.position', '顺序'), key: 'queue_position', width: tabletViewport.value ? 64 : '6%' },
  { title: t('training_core.queue.headers.job', '任务'), key: 'job_id', width: tabletViewport.value ? 220 : '19.5%' },
  { title: t('training_core.queue.headers.project', '项目 / 实验'), key: 'project', width: tabletViewport.value ? 152 : '13.5%' },
  { title: t('training_core.queue.headers.state', '状态'), key: 'state', width: tabletViewport.value ? 96 : '9%' },
  { title: t('training_core.queue.headers.priority', '优先级'), key: 'priority', width: tabletViewport.value ? 76 : '7%' },
  { title: t('training_core.queue.headers.requestGpu', '请求 GPU'), key: 'gpu_request', width: tabletViewport.value ? 100 : '9.5%' },
  { title: t('training_core.queue.headers.wait', '等待时长'), key: 'wait_seconds', width: tabletViewport.value ? 88 : '8.5%' },
  { title: t('training_core.queue.headers.estimatedWait', '预计等待'), key: 'estimated_wait_seconds', width: tabletViewport.value ? 88 : '8.5%' },
  { title: t('training_core.queue.headers.reason', '未调度原因'), key: 'unscheduled_reason', width: tabletViewport.value ? 160 : '10%' },
  { title: '', key: 'actions', width: tabletViewport.value ? 80 : '8.5%', sortable: false, align: 'end' as const },
  ]
  if (!tabletViewport.value) return allHeaders
  const tabletKeys = new Set(['queue_position', 'job_id', 'project', 'state', 'priority', 'gpu_request', 'unscheduled_reason', 'actions'])
  return allHeaders.filter(header => tabletKeys.has(header.key))
})
const filteredItems = computed(() => {
  // Vuetify clearable 清空时把 model 置为 null（非 ''），读取前需归一为字符串
  const query = (searchQuery.value ?? '').trim().toLowerCase()
  return items.value.filter(item => {
    if (projectFilter.value !== 'all' && item.project_name !== projectFilter.value) return false
    if (stateFilter.value !== 'all' && displayPhase(item) !== stateFilter.value) return false
    if (priorityFilter.value !== 'all') {
      const priority = Number(item.priority)
      if (!Number.isFinite(priority)) return false
      if (priorityFilter.value === 'positive' && priority <= 0) return false
      if (priorityFilter.value === 'zero' && priority !== 0) return false
      if (priorityFilter.value === 'negative' && priority >= 0) return false
    }
    if (!query) return true
    return [queueJobTitle(item), item.entrypoint, item.job_name, item.display_name, item.experiment_name]
      .some(value => typeof value === 'string' && value.toLowerCase().includes(query))
  })
})
const hasActiveFilters = computed(() => Boolean((searchQuery.value ?? '').trim()) || projectFilter.value !== 'all' || stateFilter.value !== 'all' || priorityFilter.value !== 'all')
// 容量区读取 `cluster-capacity`，该路由要求 `training.scheduler.capacity.read`；
// 只持 `training.scheduler.read` 的观察者（内置 viewer 角色）此前会命中 403，
// 既弹出「API错误：权限不足」提示、又在抽屉里留下永远重试失败的容量告警，故只按真实所需权限预检。
const canReadCapacity = computed(() => hasPermission('plugin.training-core.training.scheduler.capacity.read'))
const presentedItems = computed(() => detailRetained.value && selectedEntry.value && canOpenJobDetail(selectedEntry.value)
  && !filteredItems.value.some(item => sameQueueEntry(item, selectedEntry.value as QueueEntryItem))
  ? [...filteredItems.value, selectedEntry.value] : filteredItems.value)
const selectedGpuRequest = computed(() => formatGpuRequest(selectedJob.value?.gpu_request || selectedEntry.value?.gpu_request))
const selectedNodeSummary = computed(() => {
  const names = selectedJob.value?.assigned_nodes?.map(node => node.name?.trim()).filter(Boolean) || []
  if (names.length) return names.join(', ')
  const count = selectedJob.value?.assigned_node_uuids?.length || 0
  return count ? t('training_core.queue.detail.nodeCount', '{count} 个节点', { count }) : emptyText.value
})
const selectedTimelineItems = computed(() => (selectedTimeline.value?.timeline || []).slice(-6).reverse())
const actionDialogTitle = computed(() => {
  if (pendingAction.value === 'priority') return t('training_core.queue.dialogs.priority.title', '调整队列优先级')
  if (pendingAction.value === 'requeue') return t('training_core.queue.dialogs.requeue.title', '重新入队')
  if (pendingAction.value === 'cancel') return t('training_core.queue.dialogs.cancel.title', '取消调度任务')
  return ''
})
const actionDialogDescription = computed(() => {
  const jobTitle = actionEntry.value ? queueJobTitle(actionEntry.value) : ''
  if (pendingAction.value === 'priority') {
    return t('training_core.queue.dialogs.priority.description', '设置“{jobTitle}”的队列优先级。数值越大越优先。', { jobTitle })
  }
  if (pendingAction.value === 'requeue') {
    return t('training_core.queue.dialogs.requeue.description', '将“{jobTitle}”重新入队，并重新执行资源匹配。', { jobTitle })
  }
  if (pendingAction.value === 'cancel') {
    return t('training_core.queue.dialogs.cancel.description', '取消“{jobTitle}”的调度队列条目。', { jobTitle })
  }
  return ''
})
const actionConfirmLabel = computed(() => {
  if (pendingAction.value === 'priority') return t('training_core.queue.actions.updatePriority', '更新优先级')
  if (pendingAction.value === 'requeue') return t('training_core.queue.actions.requeue', '重入队')
  if (pendingAction.value === 'cancel') return t('training_core.queue.actions.confirmCancel', '确认取消排队')
  return t('training_core.common.actions.confirm', '确认')
})

function onLiveDetailsDenied(): void {
  closeSelection()
  void refreshQueueSnapshot(true)
}

function closeSelection(): void {
  detailRequestId.value++
  detailController?.abort(); detailController = null
  capacityController?.abort(); capacityController = null
  selectedEntry.value = null
  selectedJob.value = null
  selectedTimeline.value = null
  detailRetained.value = false
  detailOpen.value = false
  detailLoading.value = false
  detailError.value = ''
  capacityItems.value = null
  capacityLoading.value = false
  capacityLoaded.value = false
  if (expandedEntryKeys.value.length) expandedEntryKeys.value = []
}

async function load() { await refreshQueueSnapshot(false) }

function scheduleQueueRefresh() {
  if (destroyed || document.hidden || refreshTimer !== null) return
  if (queueController) {
    refreshPending = true
    return
  }
  refreshTimer = setTimeout(() => {
    refreshTimer = null
    void refreshQueueSnapshot(true)
  }, 250)
}

function queueVisibilityChanged() {
  if (!document.hidden) scheduleQueueRefresh()
}

async function refreshQueueSnapshot(background = true): Promise<void> {
  if (destroyed || (background && (document.hidden || !hasPermission('plugin.training-core.training.scheduler.read')))) return
  if (queueController || refreshTimer !== null) {
    refreshPending = true
    return
  }
  const controller = new AbortController()
  queueController = controller
  if (!background) { loading.value = true; errorMessage.value = '' }
  try {
    const raw = await apiCall<unknown>(
      c => c.get<unknown>(trainingEndpoints.queue.list(), { signal: controller.signal }),
      { silent: true },
    )
    if (destroyed || controller.signal.aborted) return
    const resp = parseQueueSnapshotResponse(raw)
    items.value = resp.list || []
    counts.value = resp.counts_by_state || {}
    total.value = Number.isFinite(resp.total) ? Number(resp.total) : items.value.length
    errorMessage.value = ''
    const previous = selectedEntry.value
    if (previous) {
      const updated = items.value.find(item => sameQueueEntry(item, previous))
      if (updated && canOpenJobDetail(updated)) {
        detailRetained.value = false
        selectedEntry.value = updated
        if (displayPhase(previous) !== displayPhase(updated) || previous.compute_released !== updated.compute_released) {
          void readSelectedDetail(updated, false)
        }
        capacityLoaded.value = false
        void loadCapacity()
      } else if (!updated && canOpenJobDetail(previous)) {
        // The row may have settled and left the queue. Keep the drawer only
        // after a fresh, independently authorized job detail verifies identity.
        await retainCompletedSelection(previous)
      } else if (updated || !canOpenJobDetail(previous)) {
        closeSelection()
      }
    }
  } catch (err: unknown) {
    if (destroyed || controller.signal.aborted) return
    const status = trainingApiErrorStatus(err)
    // A permission failure must never keep formerly authorized data visible.
    if (!background || status === 401 || status === 403 || status === 404) {
      items.value = []; counts.value = {}; total.value = 0
      closeSelection()
      errorMessage.value = queueLoadErrorMessage(err)
    }
  } finally {
    if (queueController === controller) queueController = null
    loading.value = false
    if (refreshPending && !destroyed) {
      refreshPending = false
      scheduleQueueRefresh()
    }
  }
}

const queueStream = useTrainingRealtimeStream<'queue'>({
  target: computed(() => ({
    ticketUrl: trainingEndpoints.queue.telemetryStreamTicket(),
    eventType: 'training.queue.updated',
    validateData: data => data.kind === 'queue' && Object.keys(data).length === 1,
  })),
  active: computed(() => hasPermission('plugin.training-core.training.scheduler.read')),
  kinds: ['queue'],
  onUpdate: scheduleQueueRefresh,
  onCatchup: scheduleQueueRefresh,
})
watch(queueStream.status, status => {
  if (fallbackTimer !== null) { clearInterval(fallbackTimer); fallbackTimer = null }
  if (status === 'open') {
    scheduleQueueRefresh()
  } else if (status === 'failed') {
    // Only while disconnected, slowly recover the authorized snapshot and retry a fresh ticket.
    fallbackTimer = setInterval(() => {
      if (destroyed || (typeof document !== 'undefined' && document.hidden)) return
      void refreshQueueSnapshot(true)
      void queueStream.reconnect()
    }, 30_000)
  }
})
watch(() => hasPermission('plugin.training-core.job.read'), allowed => {
  if (!allowed) {
    closeSelection()
    // Re-parse through the client-side redaction boundary immediately.
    items.value = items.value.map(item => ({ ...item, can_open_job_detail: false,
      job_name: null, display_name: null, project_name: null, experiment_name: null,
      entrypoint: null, last_error: null, unscheduled_reason: null,
      gpu_request: item.gpu_request ? { ...item.gpu_request, architecture: null, memory_gb: null } : null,
    }))
  }
})
watch(() => hasPermission('plugin.training-core.training.scheduler.read'), allowed => {
  if (!allowed) { queueController?.abort(); items.value = []; counts.value = {}; total.value = 0; closeSelection() }
})

/** 队列加载失败文案：区分权限不足、服务异常与其他失败，避免把 403 误报成普通加载失败。 */
function queueLoadErrorMessage(err: unknown): string {
  const status = trainingApiErrorStatus(err)
  if (status === 403) return t('training_core.queue.errors.forbidden', '当前账号没有查看调度队列的权限，请联系调度管理员开通调度查看权限。')
  if (status !== null && status >= 500) return t('training_core.queue.errors.serviceUnavailable', '调度服务暂时不可用，请稍后重试。')
  return t('training_core.queue.errors.loadFailed', '调度队列加载失败，请重试。')
}

function clearFilters() {
  searchQuery.value = ''
  projectFilter.value = 'all'
  stateFilter.value = 'all'
  priorityFilter.value = 'all'
  mobileFiltersOpen.value = false
}

function stateColor(state: string): string {
  if (state === 'queued') return 'info'
  if (state === 'scheduling' || state === 'artifact_collection_paused') return 'warning'
  if (state === 'initializing' || state === 'finalizing') return 'primary'
  if (state === 'running' || state === 'completed') return 'success'
  if (state === 'failed') return 'error'
  return 'grey'
}

function stateIcon(state: string): string {
  if (state === 'queued') return 'mdi-timer-sand'
  if (state === 'scheduling') return 'mdi-cog-outline'
  if (state === 'initializing' || state === 'finalizing') return 'mdi-progress-clock'
  if (state === 'artifact_collection_paused') return 'mdi-pause-circle-outline'
  if (state === 'running') return 'mdi-play-circle-outline'
  return 'mdi-help-circle-outline'
}

function timelineColor(status: string | null | undefined): string {
  if (status === 'completed' || status === 'success' || status === 'ready') return 'success'
  if (status === 'error' || status === 'failed') return 'error'
  if (status === 'running' || status === 'allocating') return 'primary'
  return 'grey'
}

/** 事件轨迹状态标签：复用任务详情页事件轨迹的状态词汇；未知状态回退原始值，空值回退未知状态提示。 */
function timelineStatusLabel(status: string | null | undefined): string {
  const labels: Record<string, string> = {
    completed: t('training_core.jobDetail.timeline.statuses.completed', '已完成'),
    running: t('training_core.jobDetail.timeline.statuses.running', '运行中'),
    error: t('training_core.jobDetail.timeline.statuses.error', '异常'),
    cancelled: t('training_core.jobDetail.timeline.statuses.cancelled', '已取消'),
    preempted: t('training_core.jobDetail.timeline.statuses.preempted', '被抢占'),
    failed: t('training_core.jobDetail.timeline.statuses.failed', '失败'),
  }
  const key = typeof status === 'string' ? status.trim() : ''
  return Object.prototype.hasOwnProperty.call(labels, key)
    ? labels[key]
    : (key || t('training_core.queue.states.unknown', '未知状态'))
}

function stateLabel(state: string): string {
  const labels: Record<string, string> = {
    queued: t('training_core.jobStates.queued', '排队中'),
    scheduling: t('training_core.jobStates.scheduling', '调度中'),
    initializing: t('training_core.jobStates.initializing', '初始化中'),
    running: t('training_core.jobStates.running', '运行中'),
    finalizing: t('training_core.jobStates.finalizing', '收尾中'),
    artifact_collection_paused: t('training_core.jobStates.artifactCollectionPaused', '产物收集暂停'),
    completed: t('training_core.jobStates.completed', '已完成'),
    failed: t('training_core.jobStates.failed', '失败'),
    cancelled: t('training_core.jobStates.cancelled', '已取消'),
    preempted: t('training_core.jobStates.preempted', '被抢占'),
  }
  return labels[state] || t('training_core.queue.states.unknown', '未知状态')
}

function queueReason(item: QueueEntryItem): string | null | undefined {
  if (displayPhase(item) === 'finalizing') return item.compute_released === true
    ? t('training_core.queue.detail.finalizingReleased', '训练进程已退出，计算资源已释放，正在完成产物交付与结算')
    : t('training_core.queue.detail.finalizingWaiting', '训练进程已退出，正在完成产物交付与结算')
  if (displayPhase(item) === 'artifact_collection_paused') return t('training_core.queue.detail.artifactPaused', '产物收集暂停，等待恢复')
  if (!canOpenJobDetail(item)) return stateLabel(displayPhase(item))
  return item.unscheduled_reason
}

function isAttentionItem(item: QueueEntryItem): boolean {
  return displayPhase(item) === 'artifact_collection_paused' || Boolean(item.last_error?.trim()) || (Number(item.attempts || 0) > 0 && item.state !== 'dispatched')
}

/** 将秒数转为当前语言可读的排队等待时长。 */
function formatDuration(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') return emptyText.value
  const seconds = Math.max(0, Math.floor(Number(value) || 0))
  if (seconds < 60) return t('training_core.queue.duration.seconds', '{seconds} 秒', { seconds })
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  if (minutes < 60) {
    return rest
      ? t('training_core.queue.duration.minutesSeconds', '{minutes} 分 {seconds} 秒', { minutes, seconds: rest })
      : t('training_core.queue.duration.minutes', '{minutes} 分', { minutes })
  }
  const hours = Math.floor(minutes / 60)
  const remainingMinutes = minutes % 60
  return remainingMinutes
    ? t('training_core.queue.duration.hoursMinutes', '{hours} 小时 {minutes} 分', { hours, minutes: remainingMinutes })
    : t('training_core.queue.duration.hours', '{hours} 小时', { hours })
}

function formatTime(value: number | string | null | undefined): string {
  if (!value) return emptyText.value
  const ts = Number(value)
  const date = Number.isFinite(ts)
    ? new Date(ts < 1000000000000 ? ts * 1000 : ts)
    : new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function jobKey(item: QueueEntryItem): string {
  return String(item.job_id)
}

function queueEntryKey(item: QueueEntryItem, index: number): string {
  const entryId = item.entry_id === null || item.entry_id === undefined || item.entry_id === ''
    ? `job-${jobKey(item)}`
    : String(item.entry_id)
  return `${entryId}-${index}`
}

function queueTableValue(item: QueueEntryItem): string {
  return item.entry_id === null || item.entry_id === undefined || item.entry_id === ''
    ? String(item.job_id)
    : String(item.entry_id)
}

function sameQueueEntry(left: QueueEntryItem, right: QueueEntryItem): boolean {
  if (left.entry_id !== null && left.entry_id !== undefined && left.entry_id !== '') {
    return left.entry_id === right.entry_id
  }
  return String(left.job_id) === String(right.job_id)
}

const canManageQueue = computed(() => hasPermission('plugin.training-core.training.scheduler.admin'))

/** 返回队列任务的可读标题，避免列表直接暴露内部 UUID。 */
function queueJobTitle(item: QueueEntryItem): string {
  if (!canOpenJobDetail(item)) return t('training_core.queue.restrictedJob', '训练任务')
  const candidates = [
    item.job_name,
    item.display_name,
    item.entrypoint,
    item.experiment_name,
  ]
  const title = candidates.find(value => typeof value === 'string' && value.trim())
  return title ? String(title).trim() : t('training_core.queue.jobFallback', '未命名训练任务')
}

function canOpenJobDetail(item: QueueEntryItem): boolean {
  return item.can_open_job_detail === true
    && hasPermission('plugin.training-core.job.read')
    && typeof item.job_id === 'string'
    && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(item.job_id)
}

function jobDetailPath(item: QueueEntryItem): string {
  return `/plugins/training-core/jobs/${encodeURIComponent(String(item.job_id))}`
}

function queueProjectLabel(item: QueueEntryItem): string {
  if (!canOpenJobDetail(item)) return emptyText.value
  const values = [item.project_name, item.experiment_name]
    .filter((value): value is string => typeof value === 'string' && value.trim().length > 0)
    .map(value => value.trim())
  return values.length ? values.join(' / ') : emptyText.value
}

async function loadCapacity(): Promise<void> {
  if (capacityLoaded.value || capacityLoading.value || !canReadCapacity.value || !selectedEntry.value || !canOpenJobDetail(selectedEntry.value)) return
  const controller = new AbortController()
  capacityController = controller
  capacityLoading.value = true
  capacityError.value = ''
  try {
    const raw = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.clusterCapacity.get(), { signal: controller.signal }),
      { silent: true },
    )
    if (destroyed || controller.signal.aborted || capacityController !== controller) return
    capacityItems.value = parseQueueCapacity(raw)
    capacityLoaded.value = true
  } catch {
    if (controller.signal.aborted) return
    capacityItems.value = null
    capacityError.value = t('training_core.queue.errors.capacityLoadFailed', '可见 GPU 容量暂时无法加载，请重试。')
  } finally {
    if (capacityController === controller) { capacityController = null; capacityLoading.value = false }
  }
}

async function retryCapacity(): Promise<void> {
  if (capacityLoading.value) return
  capacityLoaded.value = false
  await loadCapacity()
}

async function readSelectedDetail(item: QueueEntryItem, clear = true): Promise<QueueJobDetailItem | null> {
  if (!canOpenJobDetail(item)) return null
  detailController?.abort()
  const controller = new AbortController()
  detailController = controller
  detailLoading.value = true
  detailError.value = ''
  if (clear) { selectedJob.value = null; selectedTimeline.value = null }
  const requestId = ++detailRequestId.value
  const [jobResult, timelineResult] = await Promise.allSettled([
    apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.jobs.detail(jobKey(item)), { signal: controller.signal }), { silent: true }),
    apiCall<unknown>(client => client.get<unknown>(trainingEndpoints.jobs.timeline(jobKey(item)), { signal: controller.signal }), { silent: true }),
  ])
  if (destroyed || controller.signal.aborted || requestId !== detailRequestId.value || !selectedEntry.value || !sameQueueEntry(selectedEntry.value, item)) return null
  detailController = null
  detailLoading.value = false
  if ([jobResult, timelineResult].some(result => result.status === 'rejected' && [401, 403, 404].includes(trainingApiErrorStatus(result.reason) ?? 0))) {
    closeSelection()
    return null
  }
  if (jobResult.status === 'fulfilled') {
    const detail = parseQueueJobDetail(jobResult.value)
    if (!detail?.id || detail.id.toLowerCase() !== String(item.job_id).toLowerCase()) { closeSelection(); return null }
    selectedJob.value = detail
  }
  if (timelineResult.status === 'fulfilled') selectedTimeline.value = parseQueueTimelineResponse(timelineResult.value)
  if (!selectedJob.value && !selectedTimeline.value?.timeline?.length) {
    detailError.value = t('training_core.queue.detail.jobUnavailable', '任务详情暂不可用，以下仅展示队列快照。')
  }
  return jobResult.status === 'fulfilled' ? selectedJob.value : null
}

async function retainCompletedSelection(item: QueueEntryItem): Promise<void> {
  const detail = await readSelectedDetail(item, false)
  if (!selectedEntry.value || !sameQueueEntry(selectedEntry.value, item)) return
  if (!detail?.id || detail.id.toLowerCase() !== String(item.job_id).toLowerCase() || !canOpenJobDetail(item)) {
    closeSelection(); return
  }
  const phase = detail.execution_phase || detail.state || item.execution_phase
  selectedEntry.value = { ...item, state: 'done', execution_phase: phase, compute_released: detail.compute_released,
    queue_position: null, estimated_wait_seconds: null, unscheduled_reason: stateLabel(phase || '') }
  detailRetained.value = true
}

async function selectEntry(item: QueueEntryItem): Promise<void> {
  if (!canOpenJobDetail(item)) return
  if (selectedEntry.value && !sameQueueEntry(selectedEntry.value, item)) closeSelection()
  selectedEntry.value = item
  detailRetained.value = item.state === 'done'
  if (tabletViewport.value) expandedEntryKeys.value = [queueTableValue(item)]
  detailOpen.value = !tabletViewport.value && !mobileViewport.value
  capacityLoaded.value = false
  void loadCapacity()
  await readSelectedDetail(item)
}

function toggleEntry(item: QueueEntryItem): void {
  if (!canOpenJobDetail(item)) return
  if (compactViewport.value && selectedEntry.value && sameQueueEntry(selectedEntry.value, item)) {
    closeSelection()
    return
  }
  void selectEntry(item)
}

function formatGpuRequest(request: QueueGpuRequest | null | undefined): string {
  return formatQueueGpuRequest(request, memory => t('training_core.queue.detail.gpuMemoryPerCard', '{memory} GB/卡', { memory }))
}

function capacityLabel(pool: QueueCapacityItem): string {
  return pool.model || t('training_core.queue.detail.capacityUnspecifiedModel', '{vendor}（型号未提供）', { vendor: pool.vendor })
}

function capacityPercent(pool: QueueCapacityItem): number {
  if (pool.total_capacity <= 0) return 0
  return Math.min(100, Math.max(0, (pool.idle_capacity / pool.total_capacity) * 100))
}

function parseRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

function optionalText(value: unknown): string | null {
  return typeof value === 'string' ? value : value === null || value === undefined ? null : String(value)
}

function optionalNumber(value: unknown): number | string | null {
  if (typeof value === 'number' || typeof value === 'string') return value
  return null
}

function parseQueueEntry(value: unknown): QueueEntryItem | null {
  const record = parseRecord(value)
  if (!record || (typeof record.job_id !== 'string' && typeof record.job_id !== 'number')) return null
  const state = optionalText(record.state)
  if (!state) return null
  const authorized = record.can_open_job_detail === true && hasPermission('plugin.training-core.job.read')
    && typeof record.job_id === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(record.job_id)
  const safeGpu = parseQueueGpuRequest(record.gpu_request)
  if (!authorized && safeGpu) { safeGpu.architecture = null; safeGpu.memory_gb = null }
  return {
    entry_id: typeof record.entry_id === 'string' || typeof record.entry_id === 'number' ? record.entry_id : null,
    job_id: record.job_id,
    can_open_job_detail: authorized,
    job_name: authorized ? optionalText(record.job_name) : null,
    display_name: authorized ? optionalText(record.display_name) : null,
    project_name: authorized ? optionalText(record.project_name) : null,
    experiment_name: authorized ? optionalText(record.experiment_name) : null,
    entrypoint: authorized ? optionalText(record.entrypoint) : null,
    gpu_request: safeGpu,
    state,
    execution_phase: optionalText(record.execution_phase),
    compute_released: typeof record.compute_released === 'boolean' ? record.compute_released : undefined,
    queue_position: optionalNumber(record.queue_position),
    priority: optionalNumber(record.priority),
    wait_seconds: optionalNumber(record.wait_seconds),
    estimated_wait_seconds: optionalNumber(record.estimated_wait_seconds),
    unscheduled_reason: authorized ? optionalText(record.unscheduled_reason) : null,
    last_error: authorized ? optionalText(record.last_error) : null,
    attempts: optionalNumber(record.attempts),
    submitted_at_ts: optionalNumber(record.submitted_at_ts),
  }
}

function parseQueueSnapshotResponse(value: unknown): QueueSnapshotResponse {
  const record = parseRecord(value)
  const list = Array.isArray(record?.list)
    ? record.list.map(parseQueueEntry).filter((item): item is QueueEntryItem => item !== null)
    : []
  const rawCounts = parseRecord(record?.counts_by_state)
  const countsByState: Record<string, number> = {}
  for (const [key, count] of Object.entries(rawCounts || {})) {
    if (typeof count === 'number' && Number.isFinite(count)) countsByState[key] = count
  }
  return {
    list,
    counts_by_state: countsByState,
    total: typeof record?.total === 'number' ? record.total : list.length,
  }
}

function parseQueueJobDetail(value: unknown): QueueJobDetailItem | null {
  const record = parseRecord(value)
  if (!record) return null
  const gpuRequest = parseQueueGpuRequest(record.gpu_request ?? record.gpu_request_json)
  const assignedNodeUuids = Array.isArray(record.assigned_node_uuids)
    ? record.assigned_node_uuids.filter((value): value is string => typeof value === 'string')
    : []
  const assignedNodes = Array.isArray(record.assigned_nodes)
    ? record.assigned_nodes.map((value): QueueAssignedNode | null => {
      const node = parseRecord(value)
      return node ? { uuid: optionalText(node.uuid), name: optionalText(node.name), online: node.online === true } : null
    }).filter((value): value is QueueAssignedNode => value !== null)
    : []
  return {
    id: optionalText(record.id),
    state: optionalText(record.state),
    execution_phase: optionalText(record.execution_phase),
    compute_released: typeof record.compute_released === 'boolean' ? record.compute_released : undefined,
    priority: optionalNumber(record.priority),
    entrypoint: optionalText(record.entrypoint),
    gpu_request: gpuRequest,
    assigned_node_uuids: assignedNodeUuids,
    assigned_nodes: assignedNodes,
  }
}

function parseQueueTimelineResponse(value: unknown): QueueTimelineResponse {
  const record = parseRecord(value)
  const timeline = Array.isArray(record?.timeline)
    ? record.timeline.map((value): QueueTimelineItem | null => {
      const event = parseRecord(value)
      return event
        ? {
          phase: optionalText(event.phase),
          label: optionalText(event.label),
          event_type: optionalText(event.event_type),
          status: optionalText(event.status),
          started_at: typeof event.started_at === 'number' || typeof event.started_at === 'string' ? event.started_at : null,
        }
        : null
    }).filter((value): value is QueueTimelineItem => value !== null)
    : []
  return { timeline }
}

/** 通过应用内模态确认调度变更，避免浏览器原生弹窗中断交互和审计上下文。 */
function canMutateQueueEntry(item: QueueEntryItem | null): boolean {
  return !!item && canOpenJobDetail(item) && ['waiting', 'allocating', 'ready', 'dispatched'].includes(item.state)
    && !['finalizing', 'artifact_collection_paused', 'completed', 'failed', 'cancelled', 'preempted'].includes(displayPhase(item))
}

function canAdjustQueuePriority(item: QueueEntryItem | null): boolean {
  return item?.state === 'waiting' && canMutateQueueEntry(item)
}

function openActionDialog(item: QueueEntryItem, action: 'priority' | 'requeue' | 'cancel') {
  if (!canManageQueue.value || !(action === 'priority' ? canAdjustQueuePriority(item) : canMutateQueueEntry(item))) return
  actionEntry.value = item
  selectedEntry.value = item
  pendingAction.value = action
  priorityError.value = ''
  const current = Number(item.priority ?? 0)
  pendingPriority.value = Number.isFinite(current) ? current : 0
  actionDialog.value = true
}

function adjustPriority(item: QueueEntryItem) { openActionDialog(item, 'priority') }
function requeue(item: QueueEntryItem) { openActionDialog(item, 'requeue') }
function cancelEntry(item: QueueEntryItem) { openActionDialog(item, 'cancel') }

function closeActionDialog() {
  if (actionSubmitting.value) return
  actionDialog.value = false
  actionEntry.value = null
  pendingAction.value = null
  priorityError.value = ''
}

async function confirmAction() {
  const item = actionEntry.value
  const action = pendingAction.value
  if (!item || !action || actionSubmitting.value || !canManageQueue.value) return
  const current = items.value.find(row => jobKey(row) === jobKey(item))
  if (action === 'priority' && !canAdjustQueuePriority(current ?? null)) {
    closeActionDialog()
    return
  }
  if (!current || !canMutateQueueEntry(current)) return
  const priority = Number(pendingPriority.value)
  if (action === 'priority' && (!String(pendingPriority.value ?? '').trim() || !Number.isInteger(priority) || Math.abs(priority) > 1000)) {
    priorityError.value = t('training_core.queue.messages.invalidPriority', '优先级必须是 -1000 到 1000 之间的整数')
    return
  }
  actionSubmitting.value = true
  let completed = false
  try {
    if (action === 'priority') {
      const payload: QueuePriorityPayload = { priority }
      if (await apiCall(client => client.post(trainingEndpoints.queue.priority(jobKey(item)), payload)) == null) return
      showSuccess(t('training_core.queue.messages.priorityUpdated', '优先级已更新'))
    } else if (action === 'requeue') {
      if (await apiCall(client => client.post(trainingEndpoints.queue.requeue(jobKey(item)), {})) == null) return
      showSuccess(t('training_core.queue.messages.requeued', '队列条目已重新入队'))
    } else {
      if (await apiCall(client => client.post(trainingEndpoints.queue.cancel(jobKey(item)), {})) == null) return
      showSuccess(t('training_core.queue.messages.cancelled', '队列条目已取消'))
    }
    completed = true
    await load()
  } finally {
    actionSubmitting.value = false
    if (completed) closeActionDialog()
  }
}

function updateViewports(): void {
  if (typeof window === 'undefined') return
  compactViewport.value = window.matchMedia('(max-width: 959px)').matches
  tabletViewport.value = window.matchMedia('(min-width: 960px) and (max-width: 1199px)').matches
  mobileViewport.value = window.matchMedia('(max-width: 599px)').matches
  if (!tabletViewport.value) expandedEntryKeys.value = []
  // 进入展开行/移动卡段时收起抽屉；600–959px 段抽屉可用，不强制收起。
  if (tabletViewport.value || mobileViewport.value) detailOpen.value = false
}

onMounted(() => {
  document.addEventListener('visibilitychange', queueVisibilityChanged)
  updateViewports()
  if (typeof window !== 'undefined') {
    compactViewportQuery = window.matchMedia('(max-width: 959px)')
    tabletViewportQuery = window.matchMedia('(min-width: 960px) and (max-width: 1199px)')
    mobileViewportQuery = window.matchMedia('(max-width: 599px)')
    compactViewportQuery.addEventListener('change', updateViewports)
    tabletViewportQuery.addEventListener('change', updateViewports)
    mobileViewportQuery.addEventListener('change', updateViewports)
  }
  void load()
})

watch(expandedEntryKeys, (keys) => {
  if (!tabletViewport.value) return
  const value = keys.at(-1)
  if (value === undefined) {
    if (selectedEntry.value) closeSelection()
    return
  }
  const item = filteredItems.value.find(candidate => queueTableValue(candidate) === value)
  if (item && canOpenJobDetail(item) && (!selectedEntry.value || !sameQueueEntry(selectedEntry.value, item))) {
    void selectEntry(item)
  }
}, { deep: true })

watch(detailOpen, open => { if (!open && !mobileViewport.value && !tabletViewport.value && selectedEntry.value) closeSelection() })

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', queueVisibilityChanged)
  destroyed = true
  queueController?.abort()
  detailController?.abort()
  capacityController?.abort()
  if (refreshTimer !== null) clearTimeout(refreshTimer)
  if (fallbackTimer !== null) clearInterval(fallbackTimer)
  compactViewportQuery?.removeEventListener('change', updateViewports)
  tabletViewportQuery?.removeEventListener('change', updateViewports)
  mobileViewportQuery?.removeEventListener('change', updateViewports)
})
</script>

<style scoped>
.training-queue-view {
  min-width: 0;
  overflow-x: clip;
}

.training-queue-view__header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 16px;
}

.training-queue-view__header-copy {
  min-width: 0;
}

.training-queue-view__breadcrumb {
  color: rgb(var(--v-theme-primary));
  font-size: 12px;
  font-weight: 700;
  line-height: 1.4;
}

.training-queue-view__header-copy h1 {
  margin: 4px 0 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 18px;
  font-weight: 700;
  line-height: 1.35;
}

.training-queue-view__header-copy p {
  margin: 4px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.64);
  font-size: 13px;
  line-height: 1.5;
}

.training-queue-view__snapshot-note {
  margin-bottom: 12px;
}

.training-queue-view__snapshot-note :deep(.v-alert__content) {
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.training-queue-view__summary {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 16px;
}

.training-queue-view__metric {
  display: grid;
  grid-template-columns: auto 1fr;
  grid-template-rows: auto auto;
  align-items: center;
  column-gap: 12px;
  row-gap: 2px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 10px);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  padding: 14px 16px;
}

.training-queue-view__metric-icon {
  grid-row: 1 / -1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--queue-accent, rgb(var(--v-theme-primary))) 12%, transparent);
  color: var(--queue-accent, rgb(var(--v-theme-primary)));
}

.training-queue-view__metric-label {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  line-height: 1.3;
}

.training-queue-view__metric--waiting {
  --queue-accent: rgb(var(--v-theme-info));
}

.training-queue-view__metric--preparing {
  --queue-accent: rgb(var(--v-theme-warning));
}

.training-queue-view__metric--running {
  --queue-accent: rgb(var(--v-theme-success));
}

.training-queue-view__metric--finalizing {
  --queue-accent: rgb(var(--v-theme-primary));
}

.training-queue-view__metric--attention {
  --queue-accent: rgb(var(--v-theme-error));
}

.training-queue-view :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-queue-view__metric strong {
  display: block;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 1.35rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.25;
}

.training-queue-view__empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 44px 20px;
  text-align: center;
}

.training-queue-view__empty-state strong {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.training-queue-view__empty-state p {
  margin: 0;
  max-width: 420px;
  font-size: 12.5px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.training-queue-view__filters {
  display: grid;
  grid-template-columns: minmax(260px, 1.7fr) repeat(3, minmax(145px, 0.8fr)) auto;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
  border: 0;
  border-radius: 0;
  background: transparent;
  padding: 0;
}

.training-queue-view__search {
  min-width: 0;
}

.training-queue-view__filter-fields {
  display: contents;
}

.training-queue-view__mobile-filter-toggle {
  display: none;
}

.training-queue-view__table-panel {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.training-queue-view__table :deep(thead th) {
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
  white-space: nowrap;
}

.training-queue-view__table :deep(tbody tr) {
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-queue-view__table :deep(tbody tr:hover) {
  background: rgba(var(--v-theme-primary), 0.045);
}

.training-queue-view__table :deep(.v-table__wrapper) {
  overflow-x: auto;
}

/* Explicit header widths keep unbounded commands out of intrinsic table sizing. */
.training-queue-view__table :deep(table) {
  width: 100%;
  min-width: 1000px;
  table-layout: fixed;
}

.training-queue-view__table :deep(.v-table__wrapper > table > thead > tr > th),
.training-queue-view__table :deep(.v-table__wrapper > table > tbody > tr > td) {
  vertical-align: middle;
  padding-inline: 8px;
}

.training-queue-view__table :deep(tbody td) {
  white-space: normal;
}

.training-queue-view__job {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  max-width: 100%;
  overflow-wrap: anywhere;
}

/* 任务名/入口点可能很长：标题限 2 行、入口点限 1 行并截断，
   避免窄屏下单行长标题把行高撑高。完整值走 title 提示。 */
.training-queue-view__job strong {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  overflow-wrap: anywhere;
}

.training-queue-view__job-link {
  color: rgb(var(--v-theme-primary));
  text-decoration: none;
  text-underline-offset: 2px;
}

.training-queue-view__job-link:hover {
  text-decoration: underline;
}

.training-queue-view__job-link:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
  border-radius: 2px;
}

.training-queue-view__command {
  display: block;
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-queue-view__command:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
}

:global(.training-queue-view__command-tooltip) {
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.training-queue-view__detail-command {
  display: block;
  min-width: 0;
  max-width: 100%;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  margin-block-end: 8px;
}

.training-queue-view__priority {
  display: inline-flex;
  align-items: center;
  min-width: 40px;
  min-height: 32px;
  font-weight: 600;
}

/* 未调度原因可能很长（重试原因 + 错误码）：截断为 2 行 + title 提示全文，
   详情抽屉内仍有完整文本，避免窄屏下行高被撑到 5 行以上。 */
.training-queue-view__reason {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  max-width: 280px;
  overflow-wrap: anywhere;
  white-space: normal;
}

.training-queue-view__row-actions {
  display: flex;
  justify-content: flex-end;
  gap: 4px;
  min-width: 0;
}

.training-queue-view__row-actions :deep(.v-btn) {
  min-width: 0;
  padding-inline: 4px;
  white-space: nowrap;
}

.training-queue-view__row-actions :deep(.v-btn__prepend) {
  margin-inline-end: 2px;
}

.training-queue-view__gpu-request {
  display: inline-block;
  max-width: 100%;
  overflow-wrap: anywhere;
  white-space: normal;
}

/* 项目 / 实验标签可能很长（项目名 / 实验名）：限 2 行，完整值走 title 提示。 */
.training-queue-view__project {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  max-width: 100%;
  overflow-wrap: anywhere;
  white-space: normal;
}

/* 等待时长 / 预计等待：最多 2 行（数值行 + 预计行），每行不换行。
   不加 nowrap 时「3 小时 44 分」在表格最小宽度约束下仍折 4 行，
   是窄屏行高的实际驱动因素（2026-09-17 窄屏轮审查发现）。 */
.training-queue-view__wait-value {
  white-space: nowrap;
}

.training-queue-view__tablet-expanded-row > td {
  padding: 0 !important;
  white-space: normal !important;
}

.training-queue-view__tablet-detail {
  display: grid;
  grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr) minmax(190px, 0.8fr);
  gap: 18px;
  border: 1px solid rgba(var(--v-theme-primary), 0.24);
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), 0.035);
  margin: 10px;
  padding: 16px;
}

.training-queue-view__tablet-detail > section {
  min-width: 0;
  border-right: 1px solid rgba(var(--v-border-color), 0.14);
  padding-right: 18px;
}

.training-queue-view__tablet-detail > section:last-of-type {
  border-right: 0;
  padding-right: 0;
}

.training-queue-view__tablet-detail h3 {
  margin: 0 0 8px;
  font-size: 0.88rem;
  font-weight: 700;
}

.training-queue-view__tablet-detail p {
  margin: 0 0 12px;
  color: rgba(var(--v-theme-on-surface), 0.76);
  font-size: 0.82rem;
  line-height: 1.55;
}

.training-queue-view__tablet-detail-actions {
  display: grid;
  align-content: start;
  gap: 8px;
  min-width: 170px;
}

.training-queue-view__mobile-list {
  min-width: 0;
}

.training-queue-view__mobile-items {
  display: grid;
  gap: 10px;
}

.training-queue-view__mobile-card,
.training-queue-view__mobile-empty {
  min-width: 0;
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity));
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-queue-view__mobile-card {
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-queue-view__mobile-card:hover,
.training-queue-view__mobile-card:focus-visible,
.training-queue-view__mobile-card--selected {
  border-color: rgb(var(--v-theme-primary));
  box-shadow: 0 0 0 1px rgba(var(--v-theme-primary), 0.2);
  outline: none;
}

.training-queue-view__mobile-card-title {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
  padding-bottom: 8px;
}

.training-queue-view__mobile-card-title > .d-flex {
  flex: 0 0 auto;
}

.training-queue-view__mobile-card-identity {
  display: flex;
  flex: 1 1 240px;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.training-queue-view__mobile-rank {
  flex: 0 0 auto;
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 0.82rem;
  font-weight: 650;
  line-height: 1.5;
}

.training-queue-view__mobile-card-copy {
  display: grid;
  gap: 3px;
  min-width: 0;
}

.training-queue-view__mobile-job {
  min-width: 0;
  white-space: normal;
  overflow-wrap: anywhere;
  font-size: 0.95rem;
  font-weight: 650;
}

.training-queue-view__mobile-project {
  white-space: normal;
  overflow-wrap: anywhere;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.78rem;
  line-height: 1.4;
}

.training-queue-view__mobile-card-text {
  min-width: 0;
  padding-top: 0;
}

.training-queue-view__mobile-card-summary,
.training-queue-view__mobile-card-meta {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  min-width: 0;
  overflow-wrap: anywhere;
  font-size: 0.82rem;
  line-height: 1.45;
}

.training-queue-view__mobile-card-summary {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
}

.training-queue-view__mobile-card-meta {
  margin-top: 6px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.training-queue-view__mobile-card-meta span:first-child {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-queue-view__mobile-inline-detail {
  margin: 14px -16px -16px;
  border-top: 1px solid rgba(var(--v-border-color), 0.16);
  padding: 0 16px 16px;
}

.training-queue-view__mobile-inline-section {
  border-bottom: 1px solid rgba(var(--v-border-color), 0.14);
  padding: 14px 0;
}

.training-queue-view__mobile-inline-section h3 {
  margin: 0 0 8px;
  font-size: 0.88rem;
  font-weight: 700;
}

.training-queue-view__mobile-inline-section p {
  margin: 0 0 12px;
  color: rgba(var(--v-theme-on-surface), 0.76);
  font-size: 0.82rem;
  line-height: 1.55;
}

.training-queue-view__mobile-inline-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
  margin: 0;
}

.training-queue-view__mobile-inline-fields div {
  min-width: 0;
}

.training-queue-view__mobile-inline-fields dt {
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 0.72rem;
}

.training-queue-view__mobile-inline-fields dd {
  margin: 2px 0 0;
  overflow-wrap: anywhere;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.82rem;
  line-height: 1.4;
}

.training-queue-view__mobile-inline-actions {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  padding-top: 14px;
}

.training-queue-view__mobile-inline-actions :deep(.v-btn:last-child) {
  grid-column: 1 / -1;
}

.training-queue-view__mobile-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
  margin: 0;
}

.training-queue-view__mobile-fields > div {
  min-width: 0;
}

.training-queue-view__mobile-field--wide {
  grid-column: 1 / -1;
}

.training-queue-view__mobile-fields dt {
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 0.72rem;
  line-height: 1.35;
}

.training-queue-view__mobile-fields dd {
  margin: 2px 0 0;
  overflow-wrap: anywhere;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.82rem;
  line-height: 1.45;
}

.training-queue-view__mobile-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 4px;
  margin: 12px -8px -6px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
  padding-top: 8px;
}

.training-queue-view__detail-drawer {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-queue-view__detail-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 18px 14px;
}

.training-queue-view__detail-heading {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.training-queue-view__detail-heading strong {
  overflow-wrap: anywhere;
  font-size: 1rem;
}

.training-queue-view__detail-body {
  overflow-y: auto;
  max-height: calc(100vh - 72px);
  padding: 16px 18px 24px;
}

.training-queue-view__detail-status {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 18px;
}

.training-queue-view__priority-badge {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  border-radius: 5px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
  padding: 2px 7px;
  font-size: 0.75rem;
  font-weight: 650;
}

.training-queue-view__detail-section {
  border-top: 1px solid rgba(var(--v-border-color), 0.14);
  padding: 15px 0;
}

.training-queue-view__detail-section h3 {
  margin: 0 0 8px;
  font-size: 0.88rem;
  font-weight: 700;
}

.training-queue-view__detail-section p {
  margin: 0 0 12px;
  color: rgba(var(--v-theme-on-surface), 0.76);
  font-size: 0.82rem;
  line-height: 1.55;
}

.training-queue-view__detail-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
  margin: 0;
}

.training-queue-view__detail-fields div {
  min-width: 0;
}

.training-queue-view__detail-fields dt {
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 0.72rem;
}

.training-queue-view__detail-fields dd {
  margin: 2px 0 0;
  overflow-wrap: anywhere;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.82rem;
  line-height: 1.4;
}

.training-queue-view__capacity-list {
  display: grid;
  gap: 12px;
}

.training-queue-view__capacity-item {
  display: grid;
  gap: 5px;
}

.training-queue-view__capacity-item strong {
  overflow-wrap: anywhere;
  font-size: 0.82rem;
}

.training-queue-view__detail-events {
  display: grid;
  gap: 12px;
}

.training-queue-view__detail-event {
  display: grid;
  grid-template-columns: 10px minmax(0, 1fr);
  gap: 9px;
  align-items: start;
}

.training-queue-view__event-dot {
  width: 8px;
  height: 8px;
  margin-top: 5px;
  border-radius: 999px;
  background: rgb(var(--v-theme-secondary));
}

.training-queue-view__event-dot--success {
  background: rgb(var(--v-theme-success));
}

.training-queue-view__event-dot--error {
  background: rgb(var(--v-theme-error));
}

.training-queue-view__event-dot--primary {
  background: rgb(var(--v-theme-primary));
}

.training-queue-view__detail-event strong {
  overflow-wrap: anywhere;
  font-size: 0.82rem;
}

.training-queue-view__detail-actions {
  display: grid;
  gap: 8px;
  border-top: 1px solid rgba(var(--v-border-color), 0.14);
  padding-top: 16px;
}

/* 仅移动卡段（<600px，Vuetify sm 断点）隐藏右侧抽屉：该段详情走卡片内展开。
   600–959px 已渲染 10 列表格，点「查看」由 JS 门控打开右侧临时抽屉
   （2026-09-17 窄屏轮审查发现 600–959px 抽屉被本规则连同 JS 双重门控挡死，详情不可达）。 */
@media (max-width: 599px) {
  .training-queue-view__detail-drawer {
    display: none !important;
  }
}

@media (max-width: 420px) {
  .training-queue-view__header {
    align-items: flex-start;
  }

  .training-queue-view__header > .v-btn {
    flex: 0 0 auto;
    width: auto;
  }

  .training-queue-view__breadcrumb,
  .training-queue-view__header-copy p {
    display: none;
  }

  .training-queue-view__summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 1px;
    border: 1px solid rgba(var(--v-border-color), 0.16);
    border-radius: 8px;
    background: rgba(var(--v-border-color), 0.16);
    overflow: hidden;
  }

  .training-queue-view__metric {
    grid-template-columns: 1fr;
    grid-template-rows: auto auto auto;
    justify-items: center;
    gap: 2px;
    border: 0;
    border-radius: 0;
    background: rgb(var(--v-theme-surface));
    padding: 10px 4px;
    text-align: center;
  }

  .training-queue-view__metric:last-child {
    border-right: 0;
  }

  .training-queue-view__metric .v-icon {
    grid-row: auto;
    font-size: 22px !important;
  }

  .training-queue-view__metric strong {
    font-size: 1.05rem;
  }

  .training-queue-view__summary {
    margin-bottom: 12px;
  }

  .training-queue-view__filters {
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 8px;
    padding: 10px;
  }

  .training-queue-view__search {
    grid-column: 1;
  }

  .training-queue-view__mobile-filter-toggle {
    display: flex !important;
    grid-column: 2;
    width: auto;
    justify-content: space-between;
  }

  .training-queue-view__filter-fields {
    display: grid;
    grid-template-columns: 1fr;
    gap: 10px;
  }

  .training-queue-view__filter-fields--collapsed {
    display: none;
  }

  .training-queue-view__mobile-card-title {
    align-items: center;
  }

  .training-queue-view__mobile-card-summary,
  .training-queue-view__mobile-card-meta {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
  }

  .training-queue-view__mobile-fields {
    grid-template-columns: 1fr;
  }

  .training-queue-view__mobile-field--wide {
    grid-column: auto;
  }

  .training-queue-view__mobile-actions :deep(.v-btn) {
    flex: 1 1 auto;
    min-width: 0;
  }

  .training-queue-view__detail-fields {
    grid-template-columns: 1fr;
  }

  .training-queue-view__mobile-inline-fields {
    grid-template-columns: 1fr;
  }
}

@media (min-width: 421px) and (max-width: 959px) {
  .training-queue-view__summary {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .training-queue-view__filters {
    grid-template-columns: minmax(0, 1fr) repeat(3, minmax(120px, 0.6fr));
  }

  .training-queue-view__filters > .v-btn {
    grid-column: 1 / -1;
    justify-self: start;
  }
}

@media (min-width: 960px) and (max-width: 1199px) {
  /* 平板段同样不允许挤列：低于 1020px 时面板内横向滚动，列宽保持可读。 */
  .training-queue-view__table :deep(table) {
    min-width: 1020px;
  }

  /* 保持 2 行截断（不能用 inline-block，会关掉 -webkit-line-clamp）。 */
  .training-queue-view__project {
    display: -webkit-box;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
    overflow: hidden;
    max-width: 170px;
    overflow-wrap: anywhere;
    white-space: normal;
  }

  .training-queue-view__gpu-request {
    display: inline-block;
    max-width: 145px;
    overflow-wrap: anywhere;
    white-space: normal;
  }

  .training-queue-view__row-actions :deep(.v-btn) {
    min-width: 0;
    padding-inline: 6px;
  }

  .training-queue-view__reason {
    max-width: 180px;
  }

  .training-queue-view__tablet-detail {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }

  .training-queue-view__tablet-detail > section:nth-of-type(2) {
    border-right: 0;
    padding-right: 0;
  }

  .training-queue-view__tablet-detail-actions {
    grid-column: 1 / -1;
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
</style>
