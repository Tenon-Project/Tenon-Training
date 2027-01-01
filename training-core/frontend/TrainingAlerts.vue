<template>
  <v-container fluid class="training-alerts">
    <header class="training-alerts__header">
      <div>
        <h1 class="training-alerts__title">{{ t('training_core.alerts.title', '告警中心') }}</h1>
      </div>
      <v-btn
        color="default"
        variant="tonal"
        size="small"
        rounded="lg"
        prepend-icon="mdi-refresh"
        :loading="isRefreshing"
        :disabled="isRefreshing"
        :aria-label="t('training_core.alerts.actions.refresh', '刷新')"
        @click="refresh"
      >
        {{ t('training_core.alerts.actions.refresh', '刷新') }}
      </v-btn>
    </header>

    <section
      v-if="projectState === 'ready'"
      class="training-alerts__summary"
      :aria-label="t('training_core.alerts.summary.aria', '告警统计')"
      :aria-busy="summaryLoading"
    >
      <v-progress-linear
        v-if="summaryLoading"
        indeterminate
        color="primary"
        class="training-alerts__summary-progress"
      />
      <template v-else-if="alertSummary">
        <div class="training-alerts__summary-item training-alerts__summary-item--active">
          <span class="training-alerts__summary-icon" aria-hidden="true"><v-icon icon="mdi-bell-alert-outline" size="20" /></span>
          <div>
            <span>{{ t('training_core.alerts.summary.active', '活跃告警') }}</span>
            <strong>{{ alertSummary.active }}</strong>
          </div>
        </div>
        <div class="training-alerts__summary-item training-alerts__summary-item--resolved">
          <span class="training-alerts__summary-icon" aria-hidden="true"><v-icon icon="mdi-check-circle-outline" size="20" /></span>
          <div>
            <span>{{ t('training_core.alerts.summary.resolved', '已解决') }}</span>
            <strong>{{ alertSummary.resolved }}</strong>
          </div>
        </div>
        <div class="training-alerts__summary-item training-alerts__summary-item--error">
          <span class="training-alerts__summary-icon" aria-hidden="true"><v-icon icon="mdi-alert-circle-outline" size="20" /></span>
          <div>
            <span>{{ t('training_core.alerts.summary.error', '错误级别') }}</span>
            <strong>{{ alertSummary.error }}</strong>
          </div>
        </div>
        <div class="training-alerts__summary-item training-alerts__summary-item--total">
          <span class="training-alerts__summary-icon" aria-hidden="true"><v-icon icon="mdi-format-list-bulleted-square" size="20" /></span>
          <div>
            <span>{{ t('training_core.alerts.summary.total', '全部告警') }}</span>
            <strong>{{ alertSummary.total }}</strong>
          </div>
        </div>
      </template>
      <div v-else-if="summaryLoadError" class="training-alerts__summary-error-card" role="alert">
        <span class="training-alerts__summary-error-copy">
          <v-icon icon="mdi-alert-circle-outline" size="18" color="warning" aria-hidden="true" />
          <span>{{ summaryLoadError }}</span>
        </span>
        <v-btn variant="tonal" color="primary" size="small" rounded="lg" prepend-icon="mdi-refresh" :loading="summaryLoading" @click="loadAlertSummary">
          {{ t('training_core.alerts.actions.retry', '重试') }}
        </v-btn>
      </div>
    </section>

    <section v-if="projectState !== 'empty'" class="training-alerts__filters">
      <div class="training-alerts__filters-content">
        <v-text-field
          v-model="searchDraft"
          :placeholder="t('training_core.alerts.filters.searchPlaceholder', '搜索告警标题或摘要')"
          :aria-label="t('training_core.alerts.filters.search', '搜索')"
          prepend-inner-icon="mdi-magnify"
          :disabled="projectState !== 'ready' || loadingAlerts"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          @keydown.enter.prevent="onSearch"
          @click:clear="clearSearch"
        />
        <v-select
          :model-value="selectedProjectIds"
          :items="projectSelectItems"
          :placeholder="t('training_core.alerts.filters.allProjects', '全部项目')"
          multiple
          clearable
          persistent-placeholder
          :label="t('training_core.alerts.filters.project', '项目')"
          :aria-label="t('training_core.alerts.filters.project', '项目')"
          :loading="projectState === 'loading'"
          :disabled="projectState !== 'ready'"
          density="compact"
          variant="outlined"
          hide-details
          @update:model-value="onProjectChange"
        />
        <v-select
          :model-value="filters.status"
          :items="statusItems"
          :label="t('training_core.alerts.filters.allStatus', '全部状态')"
          :aria-label="t('training_core.alerts.filters.status', '状态')"
          :disabled="projectState !== 'ready' || loadingAlerts"
          density="compact"
          variant="outlined"
          clearable
          hide-details
          @update:model-value="onStatusChange"
        />
        <v-select
          :model-value="filters.level"
          :items="levelItems"
          :label="t('training_core.alerts.filters.allLevel', '全部级别')"
          :aria-label="t('training_core.alerts.filters.level', '级别')"
          :disabled="projectState !== 'ready' || loadingAlerts"
          density="compact"
          variant="outlined"
          clearable
          hide-details
          @update:model-value="onLevelChange"
        />
        <v-select
          :model-value="filters.alert_type"
          :items="alertTypeItems"
          :label="t('training_core.alerts.filters.allType', '全部类型')"
          :aria-label="t('training_core.alerts.filters.type', '类型')"
          :disabled="projectState !== 'ready' || loadingAlerts"
          density="compact"
          variant="outlined"
          clearable
          hide-details
          @update:model-value="onTypeChange"
        />
        <div class="training-alerts__filter-actions">
          <v-btn
            variant="tonal"
            color="primary"
            size="small"
            rounded="lg"
            :disabled="projectState !== 'ready' || loadingAlerts"
            @click="onSearch"
          >
            {{ t('training_core.alerts.filters.search', '搜索') }}
          </v-btn>
          <v-btn
            variant="text"
            size="small"
            rounded="lg"
            :disabled="!hasActiveFilters || loadingAlerts"
            @click="resetFilters"
          >
            {{ t('training_core.alerts.actions.resetFilters', '重置') }}
          </v-btn>
        </div>
      </div>
    </section>

    <TrainingLoadState
      v-if="projectState === 'error'"
      surface
      :title="t('training_core.alerts.empty.loadProjects', '无法加载可访问项目。请重试。')"
      :retry-label="t('training_core.alerts.actions.retry', '重试')"
      :loading="isRefreshing"
      @retry="refresh"
    />

    <section
      v-else-if="projectState === 'empty'"
      class="training-alerts__empty-state sm-panel"
      aria-live="polite"
    >
      <StateIllustration name="no-projects" />
      <h2 class="text-h6">{{ t('training_core.alerts.empty.noProjectsTitle', '暂无可访问训练项目') }}</h2>
      <p class="text-body-2 text-medium-emphasis mb-0">
        {{ t('training_core.alerts.empty.noProjectsDescription', '创建项目或加入项目后，可在这里查看告警。') }}
      </p>
    </section>

    <section v-else class="training-alerts__workspace" :aria-busy="projectState === 'loading' || loadingAlerts">
      <v-progress-linear
        v-if="projectState === 'loading' || loadingAlerts"
        indeterminate
        color="primary"
        class="training-alerts__progress"
      />

      <div class="training-alerts__split">
        <section class="training-alerts__list-panel" :aria-label="t('training_core.alerts.listAria', '告警列表')">
          <div class="training-alerts__list-header">
            <h2 class="text-subtitle-1 font-weight-bold mb-0">{{ t('training_core.alerts.listTitle', '告警列表') }}</h2>
            <span class="text-caption text-medium-emphasis">
              {{ t('training_core.alerts.total', '共 {count} 条', { count: total }) }}
            </span>
          </div>

          <div v-if="projectState === 'loading'" class="training-alerts__loading-list">
            <v-skeleton-loader type="list-item-two-line@4" />
          </div>

          <TrainingLoadState
            v-else-if="!loadingAlerts && alertLoadError"
            compact
            :title="alertLoadError"
            :retry-label="t('training_core.alerts.actions.retry', '重试')"
            :loading="loadingAlerts"
            @retry="loadAlerts"
          />

          <div v-else-if="!loadingAlerts && !items.length" class="training-alerts__empty-list">
            <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-alerts'" :width="136" />
            <p class="text-body-2 text-medium-emphasis mb-0">
              {{ hasActiveFilters
                ? t('training_core.alerts.empty.filtered', '没有匹配当前筛选条件的告警。')
                : t('training_core.alerts.empty.noRecords', '暂无告警记录') }}
            </p>
          </div>

          <div v-else class="training-alerts__list training-alerts__desktop-list">
            <button
              v-for="item in items"
              :key="item.id"
              type="button"
              class="training-alerts__list-item"
              :class="{ 'training-alerts__list-item--selected': item.id === selectedAlertId }"
              :aria-pressed="item.id === selectedAlertId"
              @click="selectAlert(item.id)"
            >
              <v-icon :icon="levelIcon(item.level)" :color="levelColor(item.level)" size="24" />
              <span class="training-alerts__list-item-main">
                <strong>{{ item.title }}</strong>
                <small>{{ projectNames.get(item.project_id) }} · {{ alertTypeLabel(item.alert_type) }}</small>
                <span class="training-alerts__chips">
                  <v-chip size="x-small" :color="statusColor(item.status)" variant="tonal">
                    {{ statusLabel(item.status) }}
                  </v-chip>
                  <v-chip size="x-small" variant="tonal">
                    {{ levelLabel(item.level) }}
                  </v-chip>
                </span>
              </span>
              <time class="training-alerts__list-time" :datetime="item.last_seen_at || undefined">
                {{ formatTime(item.last_seen_at) }}
              </time>
            </button>
          </div>

          <div v-if="items.length" class="training-alerts__mobile-list">
            <article
              v-for="item in items"
              :key="item.id"
              class="training-alerts__mobile-card"
              :class="{ 'training-alerts__mobile-card--selected': item.id === selectedAlertId }"
            >
              <button
                type="button"
                class="training-alerts__mobile-card-trigger"
                :aria-expanded="item.id === selectedAlertId"
                :aria-controls="`training-alert-mobile-detail-${item.id}`"
                @click="selectAlert(item.id)"
              >
                <v-icon :icon="levelIcon(item.level)" :color="levelColor(item.level)" size="22" />
                <span class="training-alerts__mobile-card-main">
                  <strong>{{ item.title }}</strong>
                  <span class="training-alerts__chips">
                    <v-chip size="x-small" :color="statusColor(item.status)" variant="tonal">
                      {{ statusLabel(item.status) }}
                    </v-chip>
                    <v-chip size="x-small" variant="tonal">
                      {{ levelLabel(item.level) }}
                    </v-chip>
                  </span>
                  <small>{{ projectNames.get(item.project_id) }} · {{ alertTypeLabel(item.alert_type) }} · {{ formatTime(item.last_seen_at) }}</small>
                </span>
                <v-icon
                  class="training-alerts__mobile-card-chevron"
                  :icon="item.id === selectedAlertId ? 'mdi-chevron-up' : 'mdi-chevron-down'"
                  size="20"
                />
              </button>

              <div
                v-if="item.id === selectedAlertId && selectedAlert"
                :id="`training-alert-mobile-detail-${item.id}`"
                class="training-alerts__mobile-card-detail"
              >
                <dl class="training-alerts__detail-meta">
                  <div>
                    <dt>{{ t('training_core.alerts.detail.type', '告警类型') }}</dt>
                    <dd>{{ alertTypeLabel(selectedAlert.alert_type) }}</dd>
                  </div>
                  <div>
                    <dt>{{ t('training_core.alerts.detail.firstSeen', '首次出现') }}</dt>
                    <dd>{{ formatTime(selectedAlert.first_seen_at) }}</dd>
                  </div>
                  <div>
                    <dt>{{ t('training_core.alerts.detail.lastSeen', '最后出现') }}</dt>
                    <dd>{{ formatTime(selectedAlert.last_seen_at) }}</dd>
                  </div>
                  <div v-if="selectedAlert.resolved_at">
                    <dt>{{ t('training_core.alerts.detail.resolvedAt', '解决时间') }}</dt>
                    <dd>{{ formatTime(selectedAlert.resolved_at) }}</dd>
                  </div>
                </dl>

                <section v-if="selectedAlert.content" class="training-alerts__detail-content">
                  <h3 class="text-subtitle-2">{{ t('training_core.alerts.detail.content', '详情') }}</h3>
                  <p class="text-body-2 mb-0">
                    <template v-if="selectedAlert.job_id && selectedAlert.job_name">
                      {{ t('training_core.alerts.detail.job', '训练任务') }}
                      <router-link :to="`/plugins/training-core/jobs/${selectedAlert.job_id}`">{{ selectedAlert.job_name }}</router-link>
                    </template>
                    {{ selectedAlert.job_content ?? selectedAlert.content }}
                  </p>
                </section>

                <v-alert v-if="resolveError" type="warning" variant="tonal" density="compact" class="mx-3 mb-3">
                  {{ resolveError }}
                </v-alert>
                <footer v-if="selectedAlert.status === 'active' && canResolve" class="training-alerts__detail-actions">
                  <v-btn
                    color="primary"
                    prepend-icon="mdi-check"
                    :loading="resolvingId === selectedAlert.id"
                    :disabled="Boolean(resolvingId)"
                    @click="onResolve(selectedAlert)"
                  >
                    {{ t('training_core.alerts.actions.resolve', '手动解决') }}
                  </v-btn>
                </footer>
              </div>
            </article>
          </div>

          <div v-if="maxPage > 1" class="training-alerts__pagination">
            <span class="text-caption text-medium-emphasis">
              {{ t('training_core.alerts.pagination.pageSummary', '第 {page} / {maxPage} 页', { page: currentPage, maxPage }) }}
            </span>
            <v-pagination
              :model-value="currentPage"
              :length="maxPage"
              density="comfortable"
              :disabled="loadingAlerts"
              :aria-label="t('training_core.alerts.pagination.aria', '告警分页')"
              @update:model-value="onPageChange"
            />
          </div>
        </section>

        <aside class="training-alerts__detail-panel" :aria-label="t('training_core.alerts.detail.aria', '告警详情')">
          <template v-if="selectedAlert">
            <header class="training-alerts__detail-header">
              <div class="training-alerts__detail-heading">
                <v-icon :icon="levelIcon(selectedAlert.level)" :color="levelColor(selectedAlert.level)" size="30" />
                <div>
                  <h2 class="text-h6 mb-1">{{ selectedAlert.title }}</h2>
                  <div class="d-flex flex-wrap ga-2">
                    <v-chip size="small" :color="statusColor(selectedAlert.status)" variant="tonal">
                      {{ statusLabel(selectedAlert.status) }}
                    </v-chip>
                    <v-chip size="small" :color="levelColor(selectedAlert.level)" variant="tonal">
                      {{ levelLabel(selectedAlert.level) }}
                    </v-chip>
                  </div>
                </div>
              </div>
            </header>

            <dl class="training-alerts__detail-meta">
              <div>
                <dt>{{ t('training_core.alerts.detail.type', '告警类型') }}</dt>
                <dd>{{ alertTypeLabel(selectedAlert.alert_type) }}</dd>
              </div>
              <div>
                <dt>{{ t('training_core.alerts.detail.firstSeen', '首次出现') }}</dt>
                <dd>{{ formatTime(selectedAlert.first_seen_at) }}</dd>
              </div>
              <div>
                <dt>{{ t('training_core.alerts.detail.lastSeen', '最后出现') }}</dt>
                <dd>{{ formatTime(selectedAlert.last_seen_at) }}</dd>
              </div>
              <div v-if="selectedAlert.resolved_at">
                <dt>{{ t('training_core.alerts.detail.resolvedAt', '解决时间') }}</dt>
                <dd>{{ formatTime(selectedAlert.resolved_at) }}</dd>
              </div>
            </dl>

            <section v-if="selectedAlert.content" class="training-alerts__detail-content">
              <h3 class="text-subtitle-2">{{ t('training_core.alerts.detail.content', '详情') }}</h3>
              <p class="text-body-2 mb-0">
                <template v-if="selectedAlert.job_id && selectedAlert.job_name">
                  {{ t('training_core.alerts.detail.job', '训练任务') }}
                  <router-link :to="`/plugins/training-core/jobs/${selectedAlert.job_id}`">{{ selectedAlert.job_name }}</router-link>
                </template>
                {{ selectedAlert.job_content ?? selectedAlert.content }}
              </p>
            </section>

            <v-alert v-if="resolveError" type="warning" variant="tonal" density="compact" class="mx-4 mb-4">
              {{ resolveError }}
            </v-alert>
            <footer v-if="selectedAlert.status === 'active' && canResolve" class="training-alerts__detail-actions">
              <v-btn
                color="primary"
                prepend-icon="mdi-check"
                :loading="resolvingId === selectedAlert.id"
                :disabled="Boolean(resolvingId)"
                @click="onResolve(selectedAlert)"
              >
                {{ t('training_core.alerts.actions.resolve', '手动解决') }}
              </v-btn>
            </footer>
          </template>

          <div v-else class="training-alerts__detail-placeholder">
            <StateIllustration name="no-alerts" />
            <h2 class="text-subtitle-1">{{ t('training_core.alerts.detail.emptyTitle', '选择一条告警查看详情') }}</h2>
            <p class="text-body-2 text-medium-emphasis mb-0">
              {{ t('training_core.alerts.detail.emptyDescription', '详情会显示该告警的真实状态与时间信息。') }}
            </p>
          </div>
        </aside>
      </div>
    </section>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { loadProjectPages, type ProjectListPage } from './composables/projectListPages.ts'
import { formatTime as fmtTime } from './composables/useFormatting.ts'
import TrainingLoadState from './components/TrainingLoadState.vue'

type AlertStatus = 'active' | 'resolved'
type AlertLevel = 'info' | 'warning' | 'error' | 'success'
type ProjectState = 'loading' | 'ready' | 'empty' | 'error'
type AlertFilterKey = keyof AlertFilters

interface TrainingAlertProject {
  id: string
  name?: string | null
}

interface TrainingAlertItem {
  id: string
  project_id: string
  job_id?: string | null
  job_name?: string | null
  job_content?: string | null
  can_resolve?: boolean
  alert_type: string
  title: string
  content?: string | null
  level: AlertLevel | string
  status: AlertStatus | string
  first_seen_at?: string | null
  last_seen_at?: string | null
  resolved_at?: string | null
}

interface ListResponse<TItem> {
  list?: TItem[]
  total?: number
  maxPage?: number
  currentPage?: number
}

interface AlertFilters {
  query: string
  status: string
  level: string
  alert_type: string
}

interface SelectItem {
  title: string
  value: string
}

interface AlertSummary {
  active: number
  resolved: number
  error: number
  total: number
}

const route = useRoute()
const router = useRouter()
const { apiCall, confirm, hasPermission, showSuccess, showError } = useTrainingApi()
const { t } = useTrainingI18n()

const projectState = ref<ProjectState>('loading')
const projects = ref<TrainingAlertProject[]>([])
const selectedProjectIds = ref<string[]>([])
const items = ref<TrainingAlertItem[]>([])
const selectedAlertId = ref('')
const total = ref(0)
const currentPage = ref(1)
const maxPage = ref(0)
const pageSize = 20
const loadingAlerts = ref(false)
const alertLoadError = ref('')
const alertSummary = ref<AlertSummary | null>(null)
const summaryLoading = ref(false)
const summaryLoadError = ref('')
const resolvingId = ref<string | null>(null)
const resolveError = ref('')
const requestGeneration = ref(0)
const summaryRequestGeneration = ref(0)
const searchDraft = ref('')

const filters = ref<AlertFilters>({
  query: '',
  status: '',
  level: '',
  alert_type: '',
})

const canResolve = computed(() => hasPermission('plugin.training-core.project.admin') && selectedAlert.value?.can_resolve === true)
const isRefreshing = computed(() => projectState.value === 'loading' || loadingAlerts.value)
const hasActiveFilters = computed(() => selectedProjectIds.value.length > 0 || Object.values(filters.value).some(Boolean))
const selectedAlert = computed(() => items.value.find((item) => item.id === selectedAlertId.value) ?? null)
const projectNames = computed(() => new Map(projects.value.map(project => [project.id, project.name])))
const projectSelectItems = computed<SelectItem[]>(() => projects.value.map((project) => ({
  title: project.name?.trim() || t('training_core.alerts.unknownProject', '未命名项目'),
  value: String(project.id),
})))

const statusItems = computed<SelectItem[]>(() => [
  { title: t('training_core.alerts.status.active', '活跃'), value: 'active' },
  { title: t('training_core.alerts.status.resolved', '已解决'), value: 'resolved' },
])

const levelItems = computed<SelectItem[]>(() => [
  { title: t('training_core.alerts.levels.info', 'Info'), value: 'info' },
  { title: t('training_core.alerts.levels.warning', 'Warning'), value: 'warning' },
  { title: t('training_core.alerts.levels.error', 'Error'), value: 'error' },
])

const alertTypeItems = computed<SelectItem[]>(() => [
  { title: t('training_core.alerts.types.gpuLowUtilization', 'GPU 低利用率'), value: 'gpu.low_utilization' },
  { title: t('training_core.alerts.types.jobSubmitted', '任务提交'), value: 'job.submitted' },
  { title: t('training_core.alerts.types.jobStarted', '任务启动'), value: 'job.started' },
  { title: t('training_core.alerts.types.jobCompleted', '任务完成'), value: 'job.completed' },
  { title: t('training_core.alerts.types.jobFailed', '任务失败'), value: 'job.failed' },
  { title: t('training_core.alerts.types.jobCancelled', '任务取消'), value: 'job.cancelled' },
  { title: t('training_core.alerts.types.jobSettled', '任务资源状态更新'), value: 'job.settled' },
  { title: t('training_core.alerts.types.jobDiagnosisUpdated', '任务诊断更新'), value: 'job.diagnosis.updated' },
  { title: t('training_core.alerts.types.jobNoLogs', '无日志'), value: 'job.no_logs' },
  { title: t('training_core.alerts.types.jobMetricsStalled', '指标停滞'), value: 'job.metrics_stalled' },
  { title: t('training_core.alerts.types.queueWaitOverdue', '排队超时'), value: 'queue.wait_overdue' },
  { title: t('training_core.alerts.types.gangSchedulingFailed', 'Gang 调度失败'), value: 'gang.scheduling_failed' },
  { title: t('training_core.alerts.types.nodeOffline', '节点离线'), value: 'node.offline' },
  { title: t('training_core.alerts.types.nodeDrained', '节点 drained'), value: 'node.drained' },
  { title: t('training_core.alerts.types.retryExhausted', '重试耗尽'), value: 'retry.exhausted' },
  { title: t('training_core.alerts.types.projectNearExhausted', '项目资源额度即将耗尽'), value: 'budget.project_near_exhausted' },
  { title: t('training_core.alerts.types.projectOverCommitted', '项目资源额度已超额'), value: 'budget.project_over_committed' },
  { title: t('training_core.alerts.types.userNearExhausted', '用户资源额度即将耗尽'), value: 'budget.user_near_exhausted' },
  { title: t('training_core.alerts.types.userOverQuota', '用户资源额度已超额'), value: 'budget.user_over_quota' },
])

function levelColor(level: string): string {
  switch (level) {
    case 'error': return 'error'
    case 'warning': return 'warning'
    case 'info': return 'info'
    case 'success': return 'success'
    default: return 'default'
  }
}

function levelIcon(level: string): string {
  switch (level) {
    case 'error': return 'mdi-alert-circle'
    case 'warning': return 'mdi-alert'
    case 'success': return 'mdi-check-circle'
    default: return 'mdi-information'
  }
}

function levelLabel(level: string): string {
  switch (level) {
    case 'error': return t('training_core.alerts.levels.error', 'Error')
    case 'warning': return t('training_core.alerts.levels.warning', 'Warning')
    case 'info': return t('training_core.alerts.levels.info', 'Info')
    case 'success': return t('training_core.alerts.levels.success', 'Success')
    default: return t('training_core.alerts.levels.unknown', '未知级别')
  }
}

function statusColor(status: string): string {
  if (status === 'active') return 'error'
  if (status === 'resolved') return 'success'
  return 'grey'
}

function statusLabel(status: string): string {
  if (status === 'active') return t('training_core.alerts.status.active', '活跃')
  if (status === 'resolved') return t('training_core.alerts.status.resolved', '已解决')
  return t('training_core.alerts.status.unknown', '未知状态')
}

function alertTypeLabel(alertType: string): string {
  return alertTypeItems.value.find((item) => item.value === alertType)?.title
    ?? t('training_core.alerts.types.unknown', '未知告警类型')
}

function formatTime(iso: string | null | undefined): string {
  return iso ? fmtTime(iso) : t('training_core.common.empty', '—')
}

function queryProjectIds(): string[] {
  const raw = route.query.projectId
  return (Array.isArray(raw) ? raw : raw ? [raw] : []).filter((id): id is string => typeof id === 'string')
}

function allowedProjectIds(ids: string[]): string[] {
  const available = new Set(projects.value.map(project => project.id))
  return [...new Set(ids)].filter(id => available.has(id)).slice(0, 200)
}

function sameProjects(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every(id => b.includes(id))
}

async function syncProjectQuery(): Promise<void> {
  await router.replace({
    query: {
      ...route.query,
      projectId: selectedProjectIds.value.length ? selectedProjectIds.value : undefined,
    },
  })
}

async function loadProjects(): Promise<void> {
  projectState.value = 'loading'
  requestGeneration.value += 1
  summaryRequestGeneration.value += 1
  items.value = []
  alertSummary.value = null
  selectedAlertId.value = ''
  loadingAlerts.value = false
  summaryLoading.value = false
  try {
    const rows = await loadProjectPages<TrainingAlertProject>(
      (page) => apiCall<ProjectListPage<TrainingAlertProject>>(
        (client) => client.get<ProjectListPage<TrainingAlertProject>>(
          trainingEndpoints.alerts.projects(),
          { params: { page, pageSize: 200 } },
        ),
        { silent: true },
      ),
      () => true,
    )
    projects.value = rows
    if (!projects.value.length) {
      selectedProjectIds.value = []
      selectedAlertId.value = ''
      alertSummary.value = null
      summaryLoadError.value = ''
      resolveError.value = ''
      projectState.value = 'empty'
      return
    }

    const requested = queryProjectIds()
    selectedProjectIds.value = allowedProjectIds(requested)
    projectState.value = 'ready'
    if (!sameProjects(requested, selectedProjectIds.value)) await syncProjectQuery()
  } catch {
    projects.value = []
    selectedProjectIds.value = []
    selectedAlertId.value = ''
    alertSummary.value = null
    summaryLoadError.value = ''
    resolveError.value = ''
    projectState.value = 'error'
  }
}

async function loadAlerts(): Promise<void> {
  if (projectState.value !== 'ready') {
    items.value = []
    total.value = 0
    maxPage.value = 0
    selectedAlertId.value = ''
    resolveError.value = ''
    return
  }

  const generation = requestGeneration.value + 1
  requestGeneration.value = generation
  loadingAlerts.value = true
  alertLoadError.value = ''
  try {
    const response = await apiCall<ListResponse<TrainingAlertItem>>(
      (client) => client.get<ListResponse<TrainingAlertItem>>(trainingEndpoints.alerts.all({
        project_ids: selectedProjectIds.value.join(','),
        status: filters.value.status,
        level: filters.value.level,
        alert_type: filters.value.alert_type,
        q: filters.value.query,
        page: currentPage.value,
        pageSize,
      })),
      { silent: true },
    )
    if (generation !== requestGeneration.value) return
    if (!response || !Array.isArray(response.list)) throw new Error('Training alert response unavailable')
    items.value = response.list
    total.value = Math.max(0, Number(response?.total ?? items.value.length))
    maxPage.value = Math.max(0, Number(response?.maxPage ?? 0))
    currentPage.value = Math.max(1, Number(response?.currentPage ?? currentPage.value))
    selectedAlertId.value = items.value.some((item) => item.id === selectedAlertId.value)
      ? selectedAlertId.value
      : String(items.value[0]?.id ?? '')
  } catch {
    if (generation !== requestGeneration.value) return
    items.value = []
    total.value = 0
    maxPage.value = 0
    selectedAlertId.value = ''
    resolveError.value = ''
    alertLoadError.value = t('training_core.alerts.empty.loadAlerts', '告警加载失败，请稍后重试。')
  } finally {
    if (generation === requestGeneration.value) {
      loadingAlerts.value = false
    }
  }
}

function parseAlertSummary(value: unknown): AlertSummary {
  if (!value || typeof value !== 'object') throw new Error('Training alert summary unavailable')
  const candidate = value as Record<string, unknown>
  const count = (field: keyof AlertSummary): number => {
    const raw = candidate[field]
    if (typeof raw !== 'number' || !Number.isFinite(raw) || raw < 0 || !Number.isInteger(raw)) {
      throw new Error(`Training alert summary ${field} is invalid`)
    }
    return raw
  }
  return {
    active: count('active'),
    resolved: count('resolved'),
    error: count('error'),
    total: count('total'),
  }
}

async function loadAlertSummary(): Promise<void> {
  if (projectState.value !== 'ready') {
    alertSummary.value = null
    summaryLoadError.value = ''
    return
  }

  const generation = summaryRequestGeneration.value + 1
  summaryRequestGeneration.value = generation
  summaryLoading.value = true
  summaryLoadError.value = ''
  try {
    const response = await apiCall<unknown>(
      (client) => client.get<unknown>(trainingEndpoints.alerts.allSummary({ project_ids: selectedProjectIds.value.join(',') })),
      { silent: true },
    )
    if (generation !== summaryRequestGeneration.value) return
    alertSummary.value = parseAlertSummary(response)
  } catch {
    if (generation !== summaryRequestGeneration.value) return
    alertSummary.value = null
    summaryLoadError.value = t('training_core.alerts.errors.loadSummary', '告警统计加载失败，请重试。')
  } finally {
    if (generation === summaryRequestGeneration.value) {
      summaryLoading.value = false
    }
  }
}

async function refresh(): Promise<void> {
  if (isRefreshing.value) return
  await loadProjects()
  await Promise.all([loadAlerts(), loadAlertSummary()])
}

function selectAlert(alertId: string): void {
  if (!items.value.some((item) => item.id === alertId)) return
  selectedAlertId.value = alertId
  resolveError.value = ''
}

function applyFilter(key: AlertFilterKey, value: unknown): void {
  if (typeof value !== 'string' && value !== null && value !== undefined) return
  const nextValue = typeof value === 'string' ? value : ''
  if (filters.value[key] === nextValue) return
  filters.value[key] = nextValue
  currentPage.value = 1
  selectedAlertId.value = ''
  resolveError.value = ''
  void loadAlerts()
}

function onProjectChange(value: unknown): void {
  if (value !== null && !Array.isArray(value)) return
  const ids = allowedProjectIds((value ?? []).filter((id: unknown): id is string => typeof id === 'string'))
  if (sameProjects(ids, selectedProjectIds.value)) return
  selectedProjectIds.value = ids
  currentPage.value = 1
  selectedAlertId.value = ''
  resolveError.value = ''
  void syncProjectQuery()
  void loadAlerts()
  void loadAlertSummary()
}

function onStatusChange(value: unknown): void {
  applyFilter('status', value)
}

function onLevelChange(value: unknown): void {
  applyFilter('level', value)
}

function onTypeChange(value: unknown): void {
  applyFilter('alert_type', value)
}

function resetFilters(): void {
  if (!hasActiveFilters.value) return
  selectedProjectIds.value = []
  void syncProjectQuery()
  filters.value = { query: '', status: '', level: '', alert_type: '' }
  searchDraft.value = ''
  currentPage.value = 1
  selectedAlertId.value = ''
  resolveError.value = ''
  void loadAlerts()
  void loadAlertSummary()
}

function onSearch(): void {
  const nextQuery = searchDraft.value.trim()
  if (filters.value.query === nextQuery) return
  filters.value.query = nextQuery
  currentPage.value = 1
  selectedAlertId.value = ''
  resolveError.value = ''
  void loadAlerts()
}

function clearSearch(): void {
  searchDraft.value = ''
  if (!filters.value.query) return
  onSearch()
}

function onPageChange(value: unknown): void {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 1 || value === currentPage.value) return
  currentPage.value = value
  selectedAlertId.value = ''
  resolveError.value = ''
  void loadAlerts()
}

async function onResolve(item: TrainingAlertItem): Promise<void> {
  if (!canResolve.value || resolvingId.value || !item.project_id || item.status !== 'active') return
  const approved = await confirm(
    t('training_core.common.confirmAction', '确认操作'),
    t('training_core.alerts.confirm.resolve', '确定手动解决告警「{title}」？', { title: item.title }),
  )
  if (!approved) return

  resolvingId.value = item.id
  resolveError.value = ''
  try {
    await apiCall<TrainingAlertItem>((client) => client.post<TrainingAlertItem>(
      trainingEndpoints.alerts.resolve(item.project_id, item.id),
    ), { silent: true })
    showSuccess(t('training_core.alerts.messages.resolved', '告警已解决'))
    // 解决动作会改变项目级统计，不应只刷新当前筛选列表而留下过期摘要。
    await Promise.all([loadAlerts(), loadAlertSummary()])
  } catch {
    resolveError.value = t('training_core.alerts.errors.resolveFailed', '告警解决失败，请重试。')
    showError(resolveError.value)
  } finally {
    resolvingId.value = null
  }
}

watch(
  () => route.query.projectId,
  () => {
    if (projectState.value !== 'ready') return
    const requested = queryProjectIds()
    const ids = allowedProjectIds(requested)
    if (sameProjects(ids, selectedProjectIds.value)) return
    selectedProjectIds.value = ids
    if (!sameProjects(requested, ids)) void syncProjectQuery()
    currentPage.value = 1
    selectedAlertId.value = ''
    resolveError.value = ''
    void loadAlerts()
    void loadAlertSummary()
  },
)

onMounted(async () => {
  await loadProjects()
  await Promise.all([loadAlerts(), loadAlertSummary()])
})
</script>

<style scoped>
.training-alerts {
  min-width: 0;
}

.training-alerts :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-alerts .v-card {
  background: rgb(var(--v-theme-surface));
}

.training-alerts__header,
.training-alerts__filters-content,
.training-alerts__list-header,
.training-alerts__pagination,
.training-alerts__detail-heading,
.training-alerts__detail-actions {
  display: flex;
  align-items: center;
}

.training-alerts__header {
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 16px;
  margin-bottom: 16px;
}

.training-alerts__title {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 18px;
  font-weight: 700;
  line-height: 1.35;
}

.training-alerts__filters {
  margin-bottom: 16px;
}

.training-alerts__summary {
  position: relative;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}

.training-alerts__summary-progress {
  position: absolute;
  z-index: 1;
  top: 0;
  right: 0;
  left: 0;
}

.training-alerts__summary-item {
  display: flex;
  align-items: center;
  min-width: 0;
  padding: 14px 16px;
  gap: 12px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 10px);
  background: rgb(var(--v-theme-surface));
}

.training-alerts__summary-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 38px;
  width: 38px;
  height: 38px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
}

.training-alerts__summary-item > div {
  display: grid;
  min-width: 0;
  gap: 2px;
}

.training-alerts__summary-item span {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
}

.training-alerts__summary-item strong {
  color: rgb(var(--v-theme-on-surface));
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 1.35rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.2;
}

.training-alerts__summary-item--active .training-alerts__summary-icon {
  background: rgba(var(--v-theme-error), 0.12);
  color: rgb(var(--v-theme-error));
}

.training-alerts__summary-item--active strong {
  color: rgb(var(--v-theme-error));
}

.training-alerts__summary-item--resolved .training-alerts__summary-icon {
  background: rgba(var(--v-theme-success), 0.12);
  color: rgb(var(--v-theme-success));
}

.training-alerts__summary-item--resolved strong {
  color: rgb(var(--v-theme-success));
}

.training-alerts__summary-item--error .training-alerts__summary-icon {
  background: rgba(var(--v-theme-warning), 0.14);
  color: rgb(var(--v-theme-warning));
}

.training-alerts__summary-item--error strong {
  color: rgb(var(--v-theme-warning));
}

.training-alerts__summary-error-card {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 10px);
  background: rgb(var(--v-theme-surface));
}

.training-alerts__summary-error-copy {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-size: 13px;
}

.training-alerts__filters-content {
  display: grid;
  grid-template-columns: minmax(200px, 1.2fr) minmax(180px, 0.9fr) repeat(3, minmax(130px, 0.7fr)) auto;
  align-items: center;
  gap: 10px;
}

.training-alerts__filter-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

@media (max-width: 1440px) {
  .training-alerts__filters-content {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .training-alerts__filter-actions {
    justify-content: flex-end;
  }
}

.training-alerts__notice {
  margin-bottom: 16px;
}

.training-alerts__workspace {
  position: relative;
}

.training-alerts__progress {
  position: absolute;
  z-index: 1;
  top: 0;
  right: 0;
  left: 0;
}

.training-alerts__split {
  display: grid;
  grid-template-columns: minmax(340px, 0.8fr) minmax(420px, 1.35fr);
  min-height: 540px;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.training-alerts__list-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.training-alerts__list-header,
.training-alerts__detail-header {
  min-height: 54px;
  padding: 12px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.training-alerts__list-header {
  justify-content: space-between;
  gap: 12px;
}

.training-alerts__list,
.training-alerts__loading-list {
  flex: 1;
}

.training-alerts__mobile-list {
  display: none;
}

.training-alerts__loading-list {
  padding: 8px 12px;
}

.training-alerts__list-item {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: start;
  width: 100%;
  min-height: 112px;
  padding: 16px;
  gap: 12px;
  border: 0;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: 0;
  color: inherit;
  background: transparent;
  text-align: left;
  cursor: pointer;
}

.training-alerts__list-item:hover,
.training-alerts__list-item--selected {
  background: rgba(var(--v-theme-primary), 0.065);
}

.training-alerts__list-item--selected {
  box-shadow: inset 3px 0 0 rgb(var(--v-theme-primary));
}

.training-alerts__list-item-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  gap: 5px;
}

.training-alerts__list-item-main strong,
.training-alerts__list-item-main small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-alerts__list-item-main small,
.training-alerts__list-time {
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 12px;
}

.training-alerts__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.training-alerts__list-time {
  padding-top: 3px;
  text-align: right;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.training-alerts__mobile-card,
.training-alerts__mobile-card-trigger,
.training-alerts__mobile-card-main {
  min-width: 0;
}

.training-alerts__empty-list,
.training-alerts__detail-placeholder,
.training-alerts__empty-state {
  display: flex;
  align-items: center;
  flex-direction: column;
  justify-content: center;
  gap: 8px;
  padding: 48px 20px;
  text-align: center;
}

.training-alerts__empty-list {
  flex: 1;
  min-height: 260px;
}

.training-alerts__detail-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.training-alerts__detail-heading {
  align-items: flex-start;
  gap: 12px;
}

.training-alerts__detail-meta {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  margin: 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  border-radius: 6px;
}

.training-alerts__detail-meta > div {
  padding: 14px 16px;
}

.training-alerts__detail-meta > div:nth-child(odd) {
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.training-alerts__detail-meta > div:nth-child(n + 3) {
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.training-alerts__detail-meta dt {
  margin-bottom: 5px;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 12px;
}

.training-alerts__detail-meta dd {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}

.training-alerts__detail-content {
  padding: 0 20px 24px;
}

.training-alerts__detail-content h3 {
  margin: 0 0 8px;
}

.training-alerts__detail-content p {
  white-space: pre-wrap;
}

.training-alerts__detail-actions {
  margin-top: auto;
  padding: 16px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.training-alerts__detail-placeholder {
  flex: 1;
  min-height: 420px;
}

.training-alerts__pagination {
  justify-content: space-between;
  padding: 10px 16px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.training-alerts__empty-state {
  min-height: 320px;
}

@media (min-width: 600px) {
  .training-alerts__empty-list > .state-illustration {
    display: none;
  }
}

@media (max-width: 1100px) {
  .training-alerts__summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .training-alerts__summary-item:nth-child(3) {
    border-left: 0;
    border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  }

  .training-alerts__summary-item:nth-child(4) {
    border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  }

  .training-alerts__filters-content {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .training-alerts__filter-actions {
    grid-column: 1 / -1;
    justify-content: flex-end;
  }
}

@media (max-width: 959px) {

  .training-alerts__split {
    grid-template-columns: 1fr;
  }

  .training-alerts__list-panel {
    border-right: 0;
    border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  }

  .training-alerts__detail-panel {
    min-height: 360px;
  }
}

@media (max-width: 599px) {

  .training-alerts__header {
    align-items: flex-start;
    flex-direction: column;
  }

  .training-alerts__filters-content {
    grid-template-columns: 1fr;
  }

  .training-alerts__summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .training-alerts__summary-item {
    padding: 16px 14px;
    gap: 10px;
  }

  .training-alerts__summary-item:nth-child(3) {
    border-left: 0;
    border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  }

  .training-alerts__summary-item:nth-child(4) {
    border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  }

  .training-alerts__summary-item strong {
    font-size: 22px;
  }

  .training-alerts__filters-content > :last-child {
    width: 100%;
  }

  .training-alerts__split:not(:has(.training-alerts__empty-list)) {
    min-height: 0;
    border: 0;
    background: transparent;
    overflow: visible;
  }

  .training-alerts__split:has(.training-alerts__empty-list) {
    min-height: 0;
  }

  .training-alerts__list-panel:not(:has(.training-alerts__empty-list)) .training-alerts__list-header {
    padding-inline: 0;
    border-bottom: 0;
    background: transparent;
  }

  .training-alerts__desktop-list,
  .training-alerts__detail-panel {
    display: none;
  }

  .training-alerts__list-panel {
    border-bottom: 0;
  }

  .training-alerts__mobile-list {
    display: grid;
    gap: 10px;
    padding: 0;
  }

  .training-alerts__mobile-card {
    overflow: hidden;
    border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
    border-radius: 8px;
    background: rgb(var(--v-theme-surface));
  }

  .training-alerts__mobile-card--selected {
    border-color: rgba(var(--v-theme-primary), 0.72);
  }

  .training-alerts__mobile-card-trigger {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: start;
    width: 100%;
    padding: 14px 12px;
    gap: 10px;
    border: 0;
    color: inherit;
    background: transparent;
    text-align: left;
  }

  .training-alerts__mobile-card-main {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .training-alerts__mobile-card-main strong,
  .training-alerts__mobile-card-main small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .training-alerts__mobile-card-main small {
    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
    font-size: 12px;
  }

  .training-alerts__mobile-card-chevron {
    margin-top: 2px;
  }

  .training-alerts__mobile-card-detail {
    border-top: 1px solid rgba(var(--v-border-color), 0.56);
  }

  .training-alerts__list-item {
    min-height: 104px;
    padding: 14px 12px;
  }

  .training-alerts__list-time {
    display: none;
  }

  .training-alerts__detail-meta {
    grid-template-columns: 1fr;
    margin: 16px 12px;
  }

  .training-alerts__detail-meta > div:nth-child(odd) {
    border-right: 0;
  }

  .training-alerts__detail-meta > div:nth-child(n + 2) {
    border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  }

  .training-alerts__detail-content {
    padding: 0 12px 20px;
  }

  .training-alerts__detail-actions {
    padding: 12px;
  }

  .training-alerts__detail-actions > * {
    width: 100%;
  }
}
</style>
