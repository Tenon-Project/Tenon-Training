<template>
  <v-container fluid class="training-projects">
    <header class="training-projects__header">
      <div class="training-projects__heading">
        <p class="training-projects__breadcrumb">{{ t('training_core.projects.breadcrumb', '训练管理 / 训练项目') }}</p>
        <h1 class="training-projects__title">{{ t('training_core.projects.title', '训练项目') }}</h1>
      </div>
      <div class="training-projects__actions">
        <v-btn
          color="default"
          variant="tonal"
          size="small"
          rounded="lg"
          prepend-icon="mdi-refresh"
          class="training-projects__toolbar-action"
          @click="load"
        >
          {{ t('training_core.projects.actions.refresh', '刷新') }}
        </v-btn>
        <v-btn v-if="canCreateProject" color="primary" variant="flat" size="small" rounded="lg" prepend-icon="mdi-plus" class="training-projects__create-button" @click="creating = true">
          {{ t('training_core.projects.actions.create', '新建项目') }}
        </v-btn>
      </div>
    </header>

    <section class="training-projects__filter-surface">
      <div class="training-projects__toolbar">
        <v-text-field
          v-model="searchQuery"
          density="compact"
          variant="outlined"
          hide-details
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.projects.searchPlaceholder', '搜索项目名称或描述')"
          class="training-projects__search"
          data-test="training-projects-search"
          clearable
        />
        <v-select
          v-model="statusFilter"
          :items="statusOptions"
          item-title="title"
          item-value="value"
          :aria-label="t('training_core.projects.fields.status', '状态')"
          density="compact"
          variant="outlined"
          hide-details
          class="training-projects__status-filter d-none d-lg-flex"
          data-test="training-projects-status-filter"
        />
        <div class="training-projects__status-chips d-lg-none" role="tablist" :aria-label="t('training_core.projects.fields.status', '状态')">
          <button
            v-for="option in statusOptionsWithCounts"
            :key="option.value"
            type="button"
            class="training-projects__status-chip"
            :class="{ 'training-projects__status-chip--active': statusFilter === option.value }"
            :aria-selected="statusFilter === option.value"
            role="tab"
            @click="statusFilter = option.value"
          >
            <span class="training-projects__status-chip-dot" :class="`training-projects__status-chip-dot--${option.value}`" aria-hidden="true" />
            <span>{{ option.title }}</span>
            <span class="training-projects__status-chip-count">{{ option.count }}</span>
          </button>
        </div>
        <div class="training-projects__toolbar-spacer" aria-hidden="true" />
        <span class="training-projects__count-pill">
          {{ t('training_core.projects.list.countShort', '共 {count} 项', { count: filteredProjects.length }) }}
        </span>
        <v-btn color="default" variant="text" size="small" rounded="lg" prepend-icon="mdi-filter-remove" class="training-projects__toolbar-reset" data-test="training-projects-reset" @click="onReset">
          {{ t('training_core.projects.actions.reset', '重置') }}
        </v-btn>
        <v-btn-toggle
          v-model="viewMode"
          mandatory
          density="compact"
          variant="outlined"
          color="primary"
          class="training-view-toggle d-none d-md-inline-flex"
          data-test="training-projects-view-toggle"
        >
          <v-btn value="cards" size="small" icon :title="t('training_core.common.viewMode.cards', '卡片视图')" :aria-label="t('training_core.common.viewMode.cards', '卡片视图')">
            <v-icon size="18">mdi-view-grid-outline</v-icon>
          </v-btn>
          <v-btn value="table" size="small" icon :title="t('training_core.common.viewMode.table', '列表视图（支持批量操作）')" :aria-label="t('training_core.common.viewMode.table', '列表视图（支持批量操作）')">
            <v-icon size="18">mdi-format-list-bulleted</v-icon>
          </v-btn>
        </v-btn-toggle>
      </div>
    </section>

    <TrainingLoadState
      v-if="loadError"
      surface
      :title="t('training_core.projects.errors.loadFailedTitle')"
      :description="t('training_core.projects.errors.loadFailedText')"
      :loading="loading"
      @retry="load"
    />

    <section v-else-if="loading || filteredProjects.length" :aria-busy="loading">
      <div v-if="viewMode === 'cards'" class="d-none d-md-block">
        <div v-if="loading && filteredProjects.length === 0" class="training-projects__card-grid">
          <v-skeleton-loader v-for="n in 6" :key="n" type="article" class="training-projects__card-skeleton" />
        </div>
        <div v-else class="training-projects__card-grid">
          <article
            v-for="item in filteredProjects"
            :key="`card-${item.id}`"
            class="training-projects__card"
            :data-test="`training-project-desktop-card-${item.id}`"
            @click="goDetail(item)"
          >
            <header class="training-projects__card-top">
              <div class="training-projects__card-identity">
                <span class="training-projects__card-icon" :class="statusIconClass(item)" aria-hidden="true">
                  <v-icon :icon="statusIcon(item)" size="20" />
                </span>
                <div class="training-projects__card-titles">
                  <button type="button" class="training-projects__card-name" :title="item.name || t('training_core.common.unset', '未设置')" @click.stop="goDetail(item)">
                    {{ item.name || t('training_core.common.unset', '未设置') }}
                  </button>
                  <div class="training-projects__card-sub">
                    <v-chip v-if="poolLabel(item)" size="x-small" variant="tonal" color="primary" class="training-projects__pool-chip" :title="poolLabel(item)">
                      <v-icon start size="12">mdi-chip</v-icon>
                      <span class="training-projects__pool-chip-label">{{ poolLabel(item) }}</span>
                    </v-chip>
                    <span v-else class="training-projects__card-pool-empty">{{ t('training_core.projects.noDefaultPool', '未绑定默认资源池') }}</span>
                  </div>
                </div>
              </div>
              <v-chip size="small" :color="statusColor(item)" variant="tonal" :prepend-icon="statusIcon(item)" class="training-projects__status-chip-pill" :title="item.deletion_reason || undefined">
                {{ statusLabel(item) }}
              </v-chip>
            </header>

            <p class="training-projects__card-desc" :class="{ 'training-projects__card-desc--empty': !item.description }">
              {{ item.description || t('training_core.projects.noDescription', '暂无项目描述') }}
            </p>

            <ProjectDeletionProgressView v-if="isDeletionActive(item)" :progress="item.deletion_progress" :state="item.deletion_state" class="mb-3" />

            <div class="training-projects__card-metrics">
              <div class="training-projects__card-metric">
                <span class="training-projects__card-metric-label">{{ t('training_core.projects.headers.experimentCount', '实验数') }}</span>
                <span class="training-projects__card-metric-value">{{ item.experiment_count ?? 0 }}</span>
              </div>
              <div class="training-projects__card-metric">
                <span class="training-projects__card-metric-label">{{ t('training_core.projects.headers.runningJobs', '运行中作业') }}</span>
                <span class="training-projects__card-metric-value" :class="{ 'training-projects__card-metric-value--active': (item.running_job_count ?? 0) > 0 }">{{ item.running_job_count ?? 0 }}</span>
              </div>
              <div class="training-projects__card-metric">
                <span class="training-projects__card-metric-label">{{ t('training_core.projects.headers.memberCount', '成员数') }}</span>
                <span class="training-projects__card-metric-value">{{ item.member_count ?? 0 }}</span>
              </div>
            </div>

            <footer class="training-projects__card-footer" @click.stop>
              <div class="training-projects__card-meta">
                <UserIdentity :user="item.created_by" :user-id="item.created_by_id" :show-secondary="false" :size="20" />
                <span class="training-projects__mono">{{ formatDateTime(item.updated_at) }}</span>
              </div>
              <ProjectRowActions
                :project-id="String(item.id)"
                :can-manage="canAdminProjects && item.can_manage_project === true"
                :busy="deleteSubmitting && String(item.id) === activeDeletionId"
                :deletion-active="isDeletionActive(item)"
                @open="goDetail(item)"
                @delete="openDelete(item)"
                @progress="openDeletionProgress(item)"
              />
            </footer>
          </article>
        </div>
      </div>

      <div v-else class="d-none d-md-block training-projects__table-surface">
        <div v-if="selectedProjectIds.length > 0" class="training-batch-bar" data-test="training-projects-batch-bar">
          <span class="training-batch-bar__count">
            {{ t('training_core.common.batch.selected', '已选择 {count} 项', { count: selectedProjectIds.length }) }}
          </span>
          <div class="training-batch-bar__actions">
            <v-btn
              size="small"
              color="error"
              variant="tonal"
              rounded="lg"
              prepend-icon="mdi-delete-outline"
              :disabled="selectedDeletableProjects.length === 0 || deleteSubmitting"
              @click="startBatchDelete"
            >
              {{ t('training_core.projects.actions.batchDelete', '批量删除') }} ({{ selectedDeletableProjects.length }})
            </v-btn>
            <v-btn size="small" variant="text" rounded="lg" @click="selectedProjectIds = []">
              {{ t('training_core.common.batch.clear', '取消选择') }}
            </v-btn>
          </div>
        </div>
        <v-data-table
          v-model="selectedProjectIds"
          :show-select="canAdminProjects"
          :item-selectable="projectSelectable"
          class="sm-list-table sm-list-table--page"
          :items="filteredProjects"
          :loading="loading && filteredProjects.length === 0"
          :loading-text="t('training_core.common.loading', '加载中...')"
          :headers="headers"
          :items-per-page-options="[10, 20, 50]"
          :items-per-page="10"
          @click:row="onProjectRowClick"
          item-value="id"
          density="comfortable"
        >
          <template #loading>
            <PluginStateView state="loading" skeleton-variant="table-rows" :skeleton-rows="5" :columns="headers.length" />
          </template>
          <template #[`item.created_by`]="{ item }">
            <UserIdentity :user="item.created_by" :user-id="item.created_by_id" :show-secondary="false" />
          </template>
          <template #[`item.name`]="{ item }">
            <div class="training-projects__project-cell">
              <button type="button" class="training-projects__project-name font-weight-medium" @click.stop="goDetail(item)">{{ item.name || t('training_core.common.unset', '未设置') }}</button>
              <span v-if="item.description" class="training-projects__project-desc">{{ item.description }}</span>
            </div>
          </template>
          <template #[`item.default_resource_pool`]="{ item }">
            <v-chip v-if="poolLabel(item)" size="x-small" variant="tonal" color="primary" class="training-projects__pool-chip" :title="poolLabel(item)">
              <span class="training-projects__pool-chip-label">{{ poolLabel(item) }}</span>
            </v-chip>
            <span v-else class="text-medium-emphasis">—</span>
          </template>
          <template #[`item.status`]="{ item }">
            <v-chip size="small" :color="statusColor(item)" variant="tonal" :prepend-icon="statusIcon(item)" :title="item.deletion_reason || undefined">{{ statusLabel(item) }}</v-chip>
            <ProjectDeletionProgressView v-if="isDeletionActive(item)" :progress="item.deletion_progress" :state="item.deletion_state" />
          </template>
          <template #[`item.updated_at`]="{ item }"><span class="training-projects__mono">{{ formatDateTime(item.updated_at) }}</span></template>
          <template #[`item.actions`]="{ item }">
            <ProjectRowActions :project-id="String(item.id)" :can-manage="canAdminProjects && item.can_manage_project === true" :busy="deleteSubmitting && String(item.id) === activeDeletionId"
              :deletion-active="isDeletionActive(item)"
              @open="goDetail(item)" @delete="openDelete(item)" @progress="openDeletionProgress(item)" />
          </template>
        </v-data-table>
      </div>

      <div class="d-md-none training-projects__mobile-list">
        <v-progress-linear v-if="loading" indeterminate color="primary" class="mb-2" />
        <div
          v-for="item in pagedProjects"
          :key="`mobile-${item.id}`"
          class="training-projects__mobile-card"
          :data-test="`training-project-card-${item.id}`"
          @click="goDetail(item)"
        >
          <div class="training-projects__mobile-card-main">
            <span class="training-projects__mobile-card-icon" :class="statusIconClass(item)" aria-hidden="true">
              <v-icon :icon="statusIcon(item)" size="22" />
            </span>
            <div class="training-projects__mobile-card-body">
              <div class="training-projects__mobile-card-title">
                <span class="training-projects__mobile-card-name" :title="item.name || t('training_core.common.unset', '未设置')">{{ item.name || t('training_core.common.unset', '未设置') }}</span>
                <ProjectRowActions :project-id="String(item.id)" :can-manage="canAdminProjects && item.can_manage_project === true" :busy="deleteSubmitting && String(item.id) === activeDeletionId"
              :deletion-active="isDeletionActive(item)"
                  @open="goDetail(item)" @delete="openDelete(item)" @progress="openDeletionProgress(item)" />
              </div>
              <p v-if="item.description" class="training-projects__mobile-card-desc">{{ item.description }}</p>
              <div class="training-projects__mobile-card-meta">
                <span class="training-projects__meta-item">
                  <v-icon size="14">mdi-account-outline</v-icon>
                  <span>{{ item.created_by?.display_name || item.created_by?.username || t('training_core.userIdentity.fallback', '未知用户') }}</span>
                </span>
                <span class="training-projects__meta-item">
                  <span class="training-projects__meta-dot" :class="statusIconClass(item)" aria-hidden="true" />
                  <span>{{ statusLabel(item) }}</span>
                </span>
                <span class="training-projects__meta-item">
                  <v-icon size="14">mdi-flask-outline</v-icon>
                  <span>{{ t('training_core.projects.mobile.tasks', '{n} 个任务', { n: item.total_job_count ?? 0 }) }}</span>
                </span>
                <span class="training-projects__meta-item">
                  <v-icon size="14">mdi-clock-outline</v-icon>
                  <span>{{ formatRelativeTime(item.updated_at) }}</span>
                </span>
              </div>
              <ProjectDeletionProgressView v-if="isDeletionActive(item)" :progress="item.deletion_progress" :state="item.deletion_state" />
            </div>
          </div>
        </div>
        <div v-if="mobilePages > 1" class="training-projects__mobile-pagination">
          <v-btn size="small" variant="text" :disabled="mobilePage <= 1" data-test="training-projects-prev" @click="mobilePage -= 1">
            <v-icon start>mdi-chevron-left</v-icon>{{ t('training_core.projects.mobile.prevPage', '上一页') }}
          </v-btn>
          <span class="training-projects__mobile-pagination-info">
            {{ t('training_core.projects.mobile.pageInfo', '{page} / {total}', { page: mobilePage, total: mobilePages }) }}
          </span>
          <v-btn size="small" variant="text" :disabled="mobilePage >= mobilePages" data-test="training-projects-next" @click="mobilePage += 1">
            {{ t('training_core.projects.mobile.nextPage', '下一页') }}<v-icon end>mdi-chevron-right</v-icon>
          </v-btn>
        </div>
      </div>


    </section>

    <div v-else class="training-projects__empty sm-list-table--page">
      <StateIllustration :name="hasActiveFilters ? 'no-search-results' : 'no-projects'" />
      <h3 class="text-h6 mt-2">
        {{ hasActiveFilters ? t('training_core.projects.empty.noMatchTitle', '没有找到匹配的项目') : t('training_core.projects.empty.noProjectsTitle', '还没有训练项目') }}
      </h3>
      <p v-if="searchQuery?.trim()" class="text-body-2 text-medium-emphasis">
        {{ t('training_core.projects.empty.noMatchText', '换个关键词试试') }}
      </p>
      <v-btn v-if="!hasActiveFilters && canCreateProject" color="primary" prepend-icon="mdi-plus" class="mt-3" @click="creating = true">
        {{ t('training_core.projects.actions.createFirst', '新建第一个项目') }}
      </v-btn>
    </div>

    <TrainingProjectFormDialog
      v-if="canCreateProject"
      v-model="creating"
      v-model:form="form"
      :submitting="submitting"
      :can-configure-quota="canConfigureInitialQuota"
      :quota-loading="quotaPolicyLoading"
      :personal-quota="personalQuota"
      @submit="onCreate"
    />
    <TrainingProjectDeleteDialog
      :model-value="deleteTarget !== null"
      :deleting="deleteSubmitting"
      :project-name="deleteTarget ? String(deleteTarget.name || '') : ''"
      :project-id="deleteTarget ? String(deleteTarget.id) : ''"
      :preview-refresh="deletePreviewRefresh"
      :result="deleteResult"
      @update:model-value="onDeleteDialogModelUpdate"
      @confirm="onDeleteConfirm"
    />
    <v-dialog :model-value="Boolean(progressTarget)" max-width="440" @update:model-value="value => { if (!value) progressTargetId = '' }">
      <v-card v-if="progressTarget" data-test="project-deletion-progress-dialog">
        <v-card-title>{{ t('training_core.projectDelete.progress.view', '查看进度') }}</v-card-title>
        <v-card-text>
          <h3 class="text-subtitle-1 mb-3">{{ progressTarget.name }}</h3>
          <ProjectDeletionProgressView :progress="progressDetails || progressTarget.deletion_progress" :state="progressTarget.deletion_state" detailed />
        </v-card-text>
        <v-card-actions class="justify-end"><v-btn variant="text" @click="progressTargetId = ''">{{ t('training_core.common.actions.close', '关闭') }}</v-btn></v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useTrainingPolling } from './composables/useTrainingPolling.ts'
import { useRouter } from 'vue-router'
import { PluginStateView } from '@tenon/plugin-ui'
import { trainingApiErrorMessage, trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { activeProjectDeletionStates, approvedProjectDeletion, useProjectDeletion, type ProjectDeletionSubmission } from './composables/useProjectDeletion.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { useTrainingViewMode } from './composables/useTrainingViewMode.ts'
import { useTrainingRealtimeStream } from './composables/useTrainingRealtimeStream.ts'
import { parseProjectActivityStatus, projectActivityStatusLabel, type ProjectActivityStatus } from './composables/projectSummaryParsers.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { loadProjectPages, type ProjectListPage } from './composables/projectListPages.ts'
import TrainingProjectFormDialog from './TrainingProjectFormDialog.vue'
import TrainingProjectDeleteDialog from './TrainingProjectDeleteDialog.vue'
import ProjectDeletionProgressView, { type ProjectDeletionProgress } from './components/ProjectDeletionProgress.vue'
import UserIdentity, { type UserIdentitySnapshot } from './components/UserIdentity.vue'
import ProjectRowActions from './components/ProjectRowActions.vue'
import TrainingLoadState from './components/TrainingLoadState.vue'

interface TrainingProjectFormModel {
  name: string
  slug: string
  pool_total_gpu_hours: string
  agent_auto_approve_threshold_gpu_hours: string
  default_image: string
  group_id: string
  description: string
}

interface TrainingProjectListItem {
  id: string | number
  name?: string | null
  description?: string | null
  created_by_id?: number | null
  created_by?: UserIdentitySnapshot | null
  member_count?: number
  experiment_count?: number
  running_job_count?: number
  total_job_count?: number
  deletion_state?: string | null
  deletion_approval_id?: string | null
  deletion_reason?: string | null
  deletion_progress?: ProjectDeletionProgress | null
  project_status?: ProjectActivityStatus | null
  job_status_counts?: ProjectJobStatusCounts
  current_user_role?: string
  can_manage_project?: boolean
  default_image?: string | null
  default_resource_pools?: { slug: string; name: string }[]
  default_resource_pool?: {
    slug: string
    name: string
  } | null
  archived?: boolean
  over_committed?: boolean
  created_at?: string | null
  updated_at?: string | null
}

type ProjectStatus = ProjectActivityStatus | 'unknown'
type ProjectStatusFilter = 'all' | ProjectActivityStatus

interface ProjectJobStatusCounts {
  running: number
  queued: number
  completed: number
  error: number
}

interface ProjectStatusOption {
  title: string
  value: ProjectStatusFilter
  count: number
}

type TrainingProjectListResponse = ProjectListPage<TrainingProjectListItem>

interface ProjectDeleteResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
  reason?: string
}

interface TrainingProjectCreatePayload {
  name: string
  pool_total_gpu_hours: string
  description: string
  slug?: string
  default_image?: string
  agent_auto_approve_threshold_gpu_hours?: string
  group_id?: number
}

interface TrainingProjectTableRow {
  item: TrainingProjectListItem
}

const router = useRouter()
const { apiCall, showSuccess, showError, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const loadError = ref(false)
const submitting = ref(false)
const creating = ref(false)
const canConfigureInitialQuota = ref(false)
const quotaPolicyLoading = ref(false)
const personalQuota = ref<{ configured: boolean; unlimited: boolean; remaining_this_cycle: string | null } | null>(null)
let quotaPolicyRead: AbortController | null = null
async function readQuotaPolicy() {
  quotaPolicyRead?.abort(); const ctl = new AbortController(); quotaPolicyRead = ctl
  canConfigureInitialQuota.value = false; personalQuota.value = null; quotaPolicyLoading.value = true
  try {
    const result = await apiCall<{ is_system_admin?: boolean; configured?: boolean; unlimited?: boolean; remaining_this_cycle?: string | null }>(c => c.get(trainingEndpoints.userPools.me(), {signal:ctl.signal}), {silent:true})
    if (ctl.signal.aborted || !creating.value || destroyed) return
    canConfigureInitialQuota.value = result?.is_system_admin === true
    if (result && typeof result.configured === 'boolean' && typeof result.unlimited === 'boolean' && (result.remaining_this_cycle === null || typeof result.remaining_this_cycle === 'string')) personalQuota.value = { configured: result.configured, unlimited: result.unlimited, remaining_this_cycle: result.remaining_this_cycle }
  } catch { /* no authorization claim means fail closed; zero-quota creation remains available */ }
  finally { if (quotaPolicyRead === ctl) quotaPolicyLoading.value = false }
}
const searchQuery = ref('')
const statusFilter = ref<ProjectStatusFilter>('all')
const hasActiveFilters = computed(() => Boolean(searchQuery.value?.trim()) || statusFilter.value !== 'all')
const viewMode = useTrainingViewMode('projects', 'cards')
const projects = ref<TrainingProjectListItem[]>([])
const selectedProjectIds = ref<Array<string | number>>([])
const batchDeleteQueue = ref<TrainingProjectListItem[]>([])
const canCreateProject = computed(() => hasPermission('plugin.training-core.project.write'))
const canAdminProjects = computed(() => hasPermission('plugin.training-core.project.admin'))
const canReadProjectJobs = computed(() => hasPermission('plugin.training-core.job.read'))
function poolLabel(item: TrainingProjectListItem): string { return (Array.isArray(item.default_resource_pools) ? item.default_resource_pools : item.default_resource_pool ? [item.default_resource_pool] : []).map(pool => pool.name).join('、') }
const deleteTarget = ref<TrainingProjectListItem | null>(null)
const deleteSubmitting = ref(false)
const activeDeletionId = ref('')
const deletePreviewRefresh = ref(0)
const progressTargetId = ref('')
const progressTarget = computed(() => projects.value.find(item => String(item.id) === progressTargetId.value) || null)
const progressDetails = ref<ProjectDeletionProgress | null>(null)
let progressRead: AbortController | null = null
let pendingListRefresh = false
async function refreshDeletionProgress() {
  const target = progressTarget.value
  if (!target?.deletion_approval_id || progressRead) return
  const id = String(target.id)
  const controller = new AbortController()
  progressRead = controller
  try {
    const result = await apiCall<{ deletion_progress?: ProjectDeletionProgress }>(c => c.get(trainingEndpoints.projects.deleteStatus(id, String(target.deletion_approval_id)), { signal: controller.signal }), { silent: true })
    if (progressTargetId.value === id && !controller.signal.aborted) progressDetails.value = result?.deletion_progress ?? null
  } catch { /* A list projection remains available when detailed status cannot be read. */ }
  finally { if (progressRead === controller) progressRead = null }
}
let refreshTimer: ReturnType<typeof setTimeout> | undefined
const deleteResult = ref<ProjectDeleteResult | null>(null)
const mobilePage = ref(1)
const mobilePageSize = 10
let listRequest = 0
let destroyed = false
let listController: AbortController | null = null
let creationIntent: { payload: string; key: string } | null = null

const defaultForm = (): TrainingProjectFormModel => ({
  name: '',
  slug: '',
  pool_total_gpu_hours: '0',
  agent_auto_approve_threshold_gpu_hours: '',
  default_image: '',
  group_id: '',
  description: '',
})
const form = ref<TrainingProjectFormModel>(defaultForm())

watch(creating, (open, prev) => {
  if (open) void readQuotaPolicy()
  if (prev && !open) {
    quotaPolicyRead?.abort(); quotaPolicyLoading.value = false; canConfigureInitialQuota.value = false; personalQuota.value = null
    form.value = defaultForm()
    creationIntent = null
  }
})

const headers = computed(() => [
  { title: t('training_core.projects.headers.name', '项目名称/描述'), key: 'name', minWidth: 180 },
  { title: t('training_core.projects.headers.owner', '所有者'), key: 'created_by', width: 160 },
  { title: t('training_core.projects.headers.memberCount', '成员数'), key: 'member_count', width: 78, minWidth: 78, align: 'center' as const },
  { title: t('training_core.projects.headers.experimentCount', '实验数'), key: 'experiment_count', width: 78, minWidth: 78, align: 'center' as const },
  { title: t('training_core.projects.headers.runningJobs', '运行中作业'), key: 'running_job_count', width: 102, minWidth: 102, align: 'center' as const },
  { title: t('training_core.projects.headers.defaultPool', '默认资源池'), key: 'default_resource_pool', width: 148, minWidth: 128 },
  { title: t('training_core.projects.headers.updatedAt', '更新时间'), key: 'updated_at', width: 132 },
  { title: t('training_core.projects.headers.status', '状态'), key: 'status', width: 96 },
  { title: t('training_core.projects.headers.actions', '操作'), key: 'actions', width: 100, align: 'end' as const, sortable: false },
])

const filteredProjects = computed(() => {
  const statusFiltered = projects.value.filter((project) => {
    if (statusFilter.value === 'all') return true
    return matchesStatus(project, statusFilter.value)
  })
  if (!searchQuery.value?.trim()) return statusFiltered
  const q = searchQuery.value.toLowerCase()
  return statusFiltered.filter(
    (p) =>
      String(p.name || '').toLowerCase().includes(q) ||
      String(p.description || '').toLowerCase().includes(q),
  )
})

watch(filteredProjects, (list) => {
  mobilePage.value = 1
  const validIds = new Set(list.map(item => String(item.id)))
  selectedProjectIds.value = selectedProjectIds.value.filter(id => validIds.has(String(id)))
})

watch(viewMode, (mode) => {
  if (mode === 'cards') selectedProjectIds.value = []
})

function projectSelectable(item: TrainingProjectListItem): boolean {
  return canAdminProjects.value && item.can_manage_project === true && !isDeletionActive(item)
}
watch(canAdminProjects, allowed => { if (!allowed) { selectedProjectIds.value=[]; batchDeleteQueue.value=[]; deleteTarget.value=null } }, { flush: 'sync' })
const selectedDeletableProjects = computed(() => {
  const selectedSet = new Set(selectedProjectIds.value.map(id => String(id)))
  return filteredProjects.value.filter(item => selectedSet.has(String(item.id)) && projectSelectable(item))
})

const mobilePages = computed(() =>
  Math.max(1, Math.ceil(filteredProjects.value.length / mobilePageSize)),
)
const pagedProjects = computed(() => {
  const start = (mobilePage.value - 1) * mobilePageSize
  return filteredProjects.value.slice(start, start + mobilePageSize)
})

const statusOptions = computed<Array<{ title: string; value: ProjectStatusFilter }>>(() => [
  { title: t('training_core.projects.filters.all', '全部状态'), value: 'all' },
  { title: t('training_core.projects.status.idle', '空闲中'), value: 'idle' },
  { title: t('training_core.projects.status.running', '运行中'), value: 'running' },
  { title: t('training_core.projects.status.error'), value: 'error' },
])

const statusOptionsWithCounts = computed<ProjectStatusOption[]>(() => statusOptions.value.map((option) => ({
  ...option,
  count: option.value === 'all'
    ? projects.value.length
    : projects.value.filter((project) => matchesStatus(project, option.value)).length,
})))

function matchesStatus(item: TrainingProjectListItem, value: ProjectStatusFilter): boolean {
  if (value === 'all') return true
  if (item.archived || item.over_committed || isDeletionActive(item) || item.deletion_state === 'failed') return false
  return projectStatus(item) === value
}

function projectStatus(item: TrainingProjectListItem): ProjectStatus {
  return canReadProjectJobs.value ? parseProjectActivityStatus(item.project_status) ?? 'unknown' : 'unknown'
}

function isDeletionActive(item: TrainingProjectListItem): boolean {
  return activeProjectDeletionStates.includes(item.deletion_state || '')
}
function statusLabel(item: TrainingProjectListItem): string {
  if (item.deletion_state === 'awaiting_execution') return t('training_core.projectDelete.states.awaitingExecution', '已批准，等待执行')
  if (item.deletion_state === 'pending_approval') return t('training_core.projectDelete.states.pendingApproval', '等待审批')
  if (item.deletion_state === 'reclaiming') return t('training_core.projectDelete.states.reclaiming', '正在回收项目资源')
  if (item.deletion_state === 'failed') return t('training_core.projectDelete.states.failed', '无法删除')
  if (item.archived) return t('training_core.projects.status.archived', '已归档')
  if (item.over_committed) return t('training_core.projects.status.overCommitted', '资源额度超额')
  const status = projectStatus(item)
  return projectActivityStatusLabel(status === 'unknown' ? null : status, t)
}

function statusColor(item: TrainingProjectListItem): string {
  if (isDeletionActive(item)) return 'warning'
  if (item.deletion_state === 'failed') return 'error'
  if (item.archived) return 'default'
  if (item.over_committed) return 'warning'
  const colors: Record<ProjectStatus, string> = {
    idle: 'default', running: 'success', error: 'error', unknown: 'default',
  }
  return colors[projectStatus(item)]
}

function statusIcon(item: TrainingProjectListItem): string {
  if (isDeletionActive(item)) return 'mdi-progress-clock'
  if (item.deletion_state === 'failed') return 'mdi-alert-circle-outline'
  if (item.archived) return 'mdi-pause-circle-outline'
  if (item.over_committed) return 'mdi-alert-circle-outline'
  const icons: Record<ProjectStatus, string> = {
    idle: 'mdi-clock-outline', running: 'mdi-play-circle-outline',
    error: 'mdi-alert-circle-outline', unknown: 'mdi-help-circle-outline',
  }
  return icons[projectStatus(item)]
}

function statusIconClass(item: TrainingProjectListItem): string {
  if (isDeletionActive(item)) return 'training-projects__status--queued'
  if (item.deletion_state === 'failed') return 'training-projects__status--error'
  if (item.archived) return 'training-projects__status--archived'
  if (item.over_committed) return 'training-projects__status--over'
  return `training-projects__status--${projectStatus(item)}`
}

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

function formatDateTime(val: string | null | undefined): string {
  if (!val) return t('training_core.common.empty', '-')
  try {
    const d = new Date(val)
    if (Number.isNaN(d.getTime())) return val
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`
  } catch {
    return val
  }
}

function formatRelativeTime(val: string | null | undefined): string {
  if (!val) return t('training_core.common.empty', '-')
  const time = Date.parse(val)
  if (Number.isNaN(time)) return val
  const diffMs = Date.now() - time
  const minute = 60_000
  if (diffMs < minute) return t('training_core.projects.time.justNow', '刚刚')
  if (diffMs < 60 * minute) {
    return t('training_core.projects.time.minutesAgo', '{n} 分钟前', { n: Math.floor(diffMs / minute) })
  }
  if (diffMs < 24 * 60 * minute) {
    return t('training_core.projects.time.hoursAgo', '{n} 小时前', { n: Math.floor(diffMs / (60 * minute)) })
  }
  if (diffMs < 30 * 24 * 60 * minute) {
    return t('training_core.projects.time.daysAgo', '{n} 天前', { n: Math.floor(diffMs / (24 * 60 * minute)) })
  }
  return formatDateTime(val)
}

function onProjectRowClick(_event: MouseEvent, row: TrainingProjectTableRow): void {
  goDetail(row.item)
}

async function load(): Promise<void> {
  await loadProjects()
}

async function loadProjects(background = false): Promise<void> {
  if (destroyed) return
  if (background && (listController || document.hidden)) {
    pendingListRefresh = true
    return
  }
  pendingListRefresh = false
  const request = ++listRequest
  listController?.abort()
  const controller = new AbortController()
  listController = controller
  if (!background) { loading.value = true; loadError.value = false }
  try {
    const rows = await loadProjectPages<TrainingProjectListItem>(
      page => apiCall<TrainingProjectListResponse>(
        c => c.get<TrainingProjectListResponse>(trainingEndpoints.projects.list(), { params: { page, pageSize: 200 }, signal: controller.signal }),
        { silent: true },
      ),
      () => !destroyed && request === listRequest,
    )
    if (request === listRequest) {
      projects.value = rows
      if (progressTargetId.value && !rows.some(item => String(item.id) === progressTargetId.value)) progressTargetId.value = ''
    }
  } catch {
    if (request === listRequest && !background) loadError.value = true
  }
  finally {
    if (request === listRequest) {
      loading.value = false
      listController = null
      if (pendingListRefresh) scheduleListRefresh()
    }
  }
}

function scheduleListRefresh() {
  if (destroyed) return
  pendingListRefresh = true
  if (listController || refreshTimer || document.hidden) return
  refreshTimer = setTimeout(() => {
    refreshTimer = undefined
    if (pendingListRefresh) void loadProjects(true)
  }, 250)
}

function resumeListRefresh() {
  if (!document.hidden && pendingListRefresh) scheduleListRefresh()
}

const projectsListStreamTarget = computed(() => ({
  ticketUrl: trainingEndpoints.projects.listTelemetryStreamTicket(),
  eventType: 'training.projects.updated',
}))
const projectsStream = useTrainingRealtimeStream<'project' | 'experiments' | 'jobs' | 'members' | 'deletion' | 'overview'>({
  target: projectsListStreamTarget,
  active: computed(() => !loadError.value && hasPermission('plugin.training-core.project.read')),
  kinds: ['project', 'experiments', 'jobs', 'members', 'deletion', 'overview'],
  onUpdate: (kind) => {
    scheduleListRefresh()
    if (kind === 'deletion' && progressTargetId.value) {
      void refreshDeletionProgress()
    }
  },
  onCatchup: () => {
    scheduleListRefresh()
    if (progressTargetId.value) void refreshDeletionProgress()
  },
})

const needsListPolling = computed(() => projects.value.some(isDeletionActive))
const needsFallback = computed(() => projectsStream.status.value !== 'open' &&
  Boolean(progressTargetId.value || needsListPolling.value))
const fallback = useTrainingPolling(async () => {
  if (!needsFallback.value) return
  await Promise.all([
    needsListPolling.value ? loadProjects(true) : undefined,
    progressTargetId.value ? refreshDeletionProgress() : undefined,
  ])
  fallback.schedule(needsFallback.value)
}, { baseDelayMs: 3000, maxDelayMs: 30000 })

watch(needsFallback, active => {
  fallback.reset()
  fallback.schedule(active)
}, { immediate: true })

watch(progressTargetId, id => {
  progressRead?.abort()
  progressRead = null
  progressDetails.value = null
  if (id) void refreshDeletionProgress()
})

onUnmounted(() => {
  quotaPolicyRead?.abort()
  destroyed = true
  listRequest++
  listController?.abort()
  clearTimeout(refreshTimer)
  document.removeEventListener('visibilitychange', resumeListRefresh)
  progressRead?.abort()
})

function onReset(): void {
  searchQuery.value = ''
  statusFilter.value = 'all'
}

function openDeletionProgress(item: TrainingProjectListItem): void {
  if (isDeletionActive(item)) progressTargetId.value = String(item.id)
}

function openDelete(item: TrainingProjectListItem): void {
  const current = projects.value.find(project => project.id === item.id)
  if (!current || !projectSelectable(current) || deleteSubmitting.value) return
  batchDeleteQueue.value = []
  deleteTarget.value = current
  deleteResult.value = null
}

function startBatchDelete(): void {
  if (!canAdminProjects.value || deleteSubmitting.value || selectedDeletableProjects.value.length === 0) return
  const [first, ...rest] = selectedDeletableProjects.value
  if (!first) return
  batchDeleteQueue.value = rest
  deleteTarget.value = first
  deleteResult.value = null
}

function advanceBatchDeleteQueue(): void {
  const next = canAdminProjects.value ? batchDeleteQueue.value.find(item => projects.value.some(p => p.id === item.id && projectSelectable(p))) : undefined
  if (next) {
    batchDeleteQueue.value = batchDeleteQueue.value.filter(item => item.id !== next.id)
    deleteTarget.value = next
    deleteResult.value = null
  } else {
    batchDeleteQueue.value = []
    deleteTarget.value = null
    deleteResult.value = null
  }
}

function onDeleteDialogModelUpdate(value: boolean): void {
  if (!value) {
    batchDeleteQueue.value = []
    deleteTarget.value = null
    deleteResult.value = null
  }
}

const projectDeletion = useProjectDeletion()
async function onDeleteConfirm(payload: ProjectDeletionSubmission): Promise<void> {
  const target = deleteTarget.value
  if (destroyed || !target || !payload?.preview_token || deleteSubmitting.value || !hasPermission('plugin.training-core.project.admin') || !projects.value.some(project => project.id === target.id && project.can_manage_project === true)) return
  const id = String(target.id)
  activeDeletionId.value = id
  const current = () => !destroyed && activeDeletionId.value === id && hasPermission('plugin.training-core.project.admin')
  deleteSubmitting.value = true
  try {
    const submitted = await projectDeletion.submit(id, payload)
    if (!current()) return
    deleteResult.value = submitted
    const result = await projectDeletion.resolve(id, submitted, current)
    if (!result || !current()) return
    deleteResult.value = result
    if (result.deleted) {
      projects.value = projects.value.filter(project => String(project.id) !== id)
      selectedProjectIds.value = selectedProjectIds.value.filter(selId => String(selId) !== id)
      showSuccess(t('training_core.projects.messages.deleted', '项目已删除'))
      advanceBatchDeleteQueue()
    } else if (approvedProjectDeletion(result)) {
      selectedProjectIds.value = selectedProjectIds.value.filter(selId => String(selId) !== id)
      advanceBatchDeleteQueue()
    }
    if (activeProjectDeletionStates.includes(result.state || '')) {
      projects.value = projects.value.map(project => String(project.id) === id ? {...project, deletion_state: result.state} : project)
    }
    if (current()) {
      deleteSubmitting.value = false
      activeDeletionId.value = ''
      void loadProjects(true)
    }
  } catch (error) {
    if (current()) {
      if (trainingApiErrorStatus(error) === 409) deletePreviewRefresh.value++
      const reason = trainingApiErrorMessage(error, t('training_core.common.errors.unknown', '未知错误'))
      deleteResult.value = { state: 'failed', reason }
      showError(reason)
    }
  } finally { if (!destroyed && activeDeletionId.value === id) { deleteSubmitting.value = false; activeDeletionId.value = '' } }
}

async function onCreate(): Promise<void> {
  if (destroyed || submitting.value || quotaPolicyLoading.value || !hasPermission('plugin.training-core.project.write') || !form.value.name?.trim()) return
  submitting.value = true
  try {
    const trimmedQuota = canConfigureInitialQuota.value ? (form.value.pool_total_gpu_hours || '').trim() : '0'
    const trimmedSlug = (form.value.slug || '').trim()
    const trimmedDefaultImage = (form.value.default_image || '').trim()
    const trimmedThreshold = (form.value.agent_auto_approve_threshold_gpu_hours || '').trim()
    const payload: TrainingProjectCreatePayload = {
      name: form.value.name.trim(),
      pool_total_gpu_hours: trimmedQuota,
      description: form.value.description,
    }
    if (trimmedSlug) payload.slug = trimmedSlug
    if (trimmedDefaultImage) payload.default_image = trimmedDefaultImage
    if (trimmedThreshold !== '') {
      payload.agent_auto_approve_threshold_gpu_hours = trimmedThreshold
    }
    if (form.value.group_id !== '') {
      payload.group_id = Number(form.value.group_id)
    }
    const intentPayload = JSON.stringify(payload)
    if (!creationIntent || creationIntent.payload !== intentPayload) {
      creationIntent = { payload: intentPayload, key: crypto.randomUUID() }
    }
    const key = creationIntent.key
    await apiCall(c => c.post(trainingEndpoints.projects.create(), payload, { headers: { 'Idempotency-Key': key } }), { silent: true })
    if (destroyed || !hasPermission('plugin.training-core.project.write')) return
    creationIntent = null
    showSuccess(t('training_core.projects.messages.created', '项目已创建'))
    creating.value = false
    form.value = defaultForm()
    await load()
  } catch (error) {
    if (!destroyed && hasPermission('plugin.training-core.project.write')) {
      showError(trainingApiErrorMessage(error, t('training_core.common.errors.unknown', '未知错误')))
    }
  }
  finally { if (!destroyed) submitting.value = false }
}

function goDetail(item: TrainingProjectListItem): void {
  router.push(`/plugins/training-core/projects/${item.id}`)
}

onMounted(() => {
  document.addEventListener('visibilitychange', resumeListRefresh)
  load()
})
</script>

<style scoped>
.training-projects__header {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  flex-wrap: wrap;
  gap: 16px;
  margin-bottom: 16px;
}

.training-projects__heading {
  min-width: 0;
}

.training-projects__breadcrumb {
  margin: 0 0 8px;
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 12px;
}

.training-projects__title {
  margin: 0;
  color: rgb(var(--v-theme-on-background));
  font-size: 1.5rem;
  font-weight: 700;
  line-height: 1.3;
}

.training-projects__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.training-projects :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-projects__toolbar-action,
.training-projects__create-button {
  height: 32px !important;
  padding-inline: 12px !important;
  font-size: 12.5px;
  font-weight: 600;
}

.training-projects__filter-surface,
.training-projects__table-surface {
  min-width: 0;
}

.training-projects__table-surface {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  overflow: hidden;
}

.training-projects__table-surface :deep(.v-table) { background: rgb(var(--v-theme-surface)); }
.training-projects__table-surface :deep(thead th) {
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}
.training-projects__table-surface :deep(tbody tr) {
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}
.training-projects__table-surface :deep(tbody tr:hover) {
  background: rgba(var(--v-theme-primary), 0.045);
}
.training-projects__table-surface :deep(tbody td) { height: 60px; }

.training-projects__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.training-projects__error {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 260px;
  padding: 48px 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.62);
  text-align: center;
}

.training-projects__filter-surface {
  margin-bottom: 16px;
  padding: 12px 14px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
}

.training-projects__count-pill {
  display: inline-flex;
  align-items: center;
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  background: rgba(var(--v-theme-surface-variant), 0.72);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.training-projects__card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(330px, 1fr));
  gap: 16px;
}

.training-projects__card-skeleton {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 12px;
  overflow: hidden;
}

.training-projects__card {
  display: flex;
  flex-direction: column;
  min-width: 0;
  padding: 18px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 12px;
  background: rgb(var(--v-theme-surface));
  cursor: pointer;
  transition: transform 150ms ease;
}

.training-projects__card:hover {
  border-color: rgba(var(--v-theme-primary), 0.42);
  box-shadow: 0 6px 20px rgba(15, 23, 42, 0.06);
  transform: translateY(-1px);
}

.training-projects__card-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}

.training-projects__card-identity {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  min-width: 0;
  flex: 1 1 auto;
}

.training-projects__card-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  flex: 0 0 auto;
}

.training-projects__card-titles {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  flex: 1 1 auto;
}

.training-projects__card-name {
  display: block;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.35;
  text-align: start;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-projects__card:hover .training-projects__card-name {
  color: rgb(var(--v-theme-primary));
}

.training-projects__card-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.training-projects__card-pool-empty {
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.45);
}

.training-projects__status-chip-pill {
  flex: 0 0 auto;
}

.training-projects__card-desc {
  margin: 0 0 14px;
  min-height: 20px;
  color: rgba(var(--v-theme-on-surface), 0.66);
  font-size: 13px;
  line-height: 1.5;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}

.training-projects__card-desc--empty {
  color: rgba(var(--v-theme-on-surface), 0.4);
}

.training-projects__card-metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  padding: 10px 12px;
  margin-bottom: 14px;
  border-radius: 8px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface)));
}

.training-projects__card-metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.training-projects__card-metric-label {
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  white-space: nowrap;
}

.training-projects__card-metric-value {
  font-size: 16px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: rgb(var(--v-theme-on-surface));
  line-height: 1.25;
}

.training-projects__card-metric-value--active {
  color: rgb(var(--v-theme-success));
}

.training-projects__card-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: auto;
  padding-top: 12px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-projects__card-meta {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex-wrap: wrap;
}

.training-projects__toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  padding: 0;
}

.training-projects__toolbar-spacer {
  flex: 1 1 24px;
  min-width: 0;
}

.training-projects__search {
  flex: 1 1 240px;
  min-width: 220px;
  max-width: 420px;
}

.training-projects__status-filter {
  width: 180px;
  flex: 0 1 180px;
  min-width: 148px;
}

.training-projects__status-chips {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 100%;
  min-width: 0;
  overflow-x: auto;
  padding-bottom: 2px;
  scrollbar-width: thin;
}

.training-projects__status-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  flex: 0 0 auto;
  min-height: 38px;
  padding: 0 13px;
  border: 1px solid rgba(var(--v-border-color), 0.42);
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  white-space: nowrap;
}

.training-projects__status-chip--active {
  border-color: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.06);
}

.training-projects__status-chip-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: rgba(var(--v-theme-on-surface), 0.4);
}

.training-projects__status-chip-dot--active {
  background: #10b981;
}

.training-projects__status-chip-dot--running {
  background: #10b981;
}

.training-projects__status-chip-dot--queued {
  background: #f59e0b;
}

.training-projects__status-chip-dot--completed {
  background: #3b82f6;
}

.training-projects__status-chip-dot--error {
  background: #ef4444;
}

.training-projects__status-chip-dot--stopped {
  background: rgba(var(--v-theme-on-surface), 0.45);
}

.training-projects__status-chip-dot--over_committed {
  background: #f59e0b;
}

.training-projects__status-chip-dot--archived {
  background: rgba(var(--v-theme-on-surface), 0.45);
}

.training-projects__status-chip-count {
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.training-projects__list-header {
  padding: 12px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.training-projects__list-header h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 16px;
  font-weight: 650;
}

.training-projects__list-header h2 span {
  color: rgba(var(--v-theme-on-surface), 0.52);
  font-size: 13px;
  font-weight: 500;
}

.training-projects :deep(.v-table__wrapper) {
  overflow-x: auto;
}

.training-projects :deep(.v-data-table__table) {
  width: 100%;
  min-width: 960px;
  table-layout: auto;
}

.training-projects :deep(th),
.training-projects :deep(td) {
  white-space: nowrap;
}

.training-projects :deep(td:first-child) {
  max-width: 280px;
  white-space: normal;
}

.training-projects :deep(.v-data-table__th) {
  box-sizing: border-box;
  white-space: nowrap;
}

.training-projects :deep(.v-data-table__td) {
  box-sizing: border-box;
  min-width: 0;
  overflow: hidden;
}

.training-projects :deep(.v-table__wrapper > table > thead > tr > th),
.training-projects :deep(.v-table__wrapper > table > tbody > tr > td) {
  padding-right: 10px;
  padding-left: 10px;
}

.training-projects :deep(.v-data-table__th:nth-child(3)),
.training-projects :deep(.v-data-table__td:nth-child(3)),
.training-projects :deep(.v-data-table__th:nth-child(4)),
.training-projects :deep(.v-data-table__td:nth-child(4)),
.training-projects :deep(.v-data-table__th:nth-child(5)),
.training-projects :deep(.v-data-table__td:nth-child(5)) {
  min-width: 78px;
}

.training-projects :deep(.v-data-table__th:nth-child(5)),
.training-projects :deep(.v-data-table__td:nth-child(5)) {
  min-width: 102px;
}

.training-projects :deep(.v-data-table__th:nth-child(8)),
.training-projects :deep(.v-data-table__td:nth-child(8)),
.training-projects :deep(.v-data-table__th:nth-child(9)),
.training-projects :deep(.v-data-table__td:nth-child(9)) {
  white-space: nowrap;
}

.training-projects :deep(.v-data-table__td:nth-child(8) .v-chip) {
  flex: 0 0 auto;
  white-space: nowrap;
}

.training-projects__compact-table-wrap {
  padding: 0 16px 16px;
}

.training-projects__compact-table {
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), 0.32);
  border-radius: 8px;
}

.training-projects__compact-table :deep(th) {
  height: 52px;
  background: rgba(var(--v-theme-primary), 0.025);
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-size: 13px;
  font-weight: 650;
  white-space: nowrap;
}

.training-projects__compact-table :deep(td) {
  height: 78px;
  border-bottom-color: rgba(var(--v-border-color), 0.22);
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
}

.training-projects__compact-table :deep(tr:last-child td) {
  border-bottom: 0;
}

.training-projects__project-cell {
  display: grid;
  gap: 2px;
  min-width: 140px;
  max-width: 320px;
}

.training-projects__project-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

button.training-projects__project-name {
  color: rgb(var(--v-theme-primary));
  text-align: start;
  cursor: pointer;
}
button.training-projects__project-name:hover { text-decoration: underline; }
button.training-projects__project-name:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px; }

.training-projects__project-desc {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-projects__pool-chip {
  max-inline-size: 160px;
}

.training-projects__pool-chip :deep(.v-chip__content) {
  min-inline-size: 0;
}

.training-projects__pool-chip-label {
  display: block;
  min-inline-size: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}


.training-projects__mobile-list {
  display: grid;
  gap: 0;
  padding: 0 16px 16px;
}

.training-projects__mobile-card {
  min-width: 0;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.28);
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-projects__mobile-card:hover {
  background: rgba(var(--v-theme-primary), 0.025);
}

.training-projects__mobile-card-main {
  min-width: 0;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 20px 8px;
}

.training-projects__mobile-card-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: 50%;
  flex: 0 0 auto;
  margin-top: 2px;
}

.training-projects__status--ok {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.12);
}

.training-projects__status--running {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.12);
}

.training-projects__status--queued {
  color: rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), 0.14);
}

.training-projects__status--idle,
.training-projects__status--unknown {
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.training-projects__status--error {
  color: rgb(var(--v-theme-error));
  background: rgba(var(--v-theme-error), 0.12);
}

.training-projects__status--over {
  color: rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), 0.14);
}

.training-projects__status--archived {
  color: rgba(var(--v-theme-on-surface), 0.55);
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.training-projects__mobile-card-body {
  flex: 1 1 auto;
  min-width: 0;
}

.training-projects__mobile-card-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.training-projects__mobile-card-name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-projects__mobile-card-desc {
  margin: 4px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 13px;
  line-height: 1.45;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}

.training-projects__mobile-card-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 14px;
  margin-top: 10px;
}

.training-projects__meta-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  min-width: 0;
}

.training-projects__meta-item > span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-projects__meta-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
  flex: 0 0 auto;
}

.training-projects__meta-dot.training-projects__status--ok {
  background: #10b981;
}

.training-projects__meta-dot.training-projects__status--running {
  background: #10b981;
}

.training-projects__meta-dot.training-projects__status--queued {
  background: #f59e0b;
}

.training-projects__meta-dot.training-projects__status--idle,
.training-projects__meta-dot.training-projects__status--unknown {
  background: rgba(var(--v-theme-on-surface), 0.45);
}

.training-projects__meta-dot.training-projects__status--error {
  background: #ef4444;
}

.training-projects__meta-dot.training-projects__status--over {
  background: #f59e0b;
}

.training-projects__meta-dot.training-projects__status--archived {
  background: rgba(var(--v-theme-on-surface), 0.45);
}

.training-projects__mobile-pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding-top: 4px;
}

.training-projects__mobile-pagination-info {
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 12px;
}

.training-projects__compact-pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 8px 0 4px;
}

.training-projects__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 64px 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  background: rgb(var(--v-theme-surface));
  border-radius: 8px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  text-align: center;
}

@media (max-width: 1279px) {
  .training-projects__search {
    flex: 1 1 100%;
    max-width: none;
  }

  .training-projects__toolbar-spacer {
    display: none;
  }
}

@media (max-width: 959px) {
  .training-projects__header {
    align-items: flex-start;
  }

  .training-projects__actions {
    width: 100%;
  }

  .training-projects__create-button {
    flex: 1 1 auto;
    min-height: 44px;
  }

  .training-projects__toolbar {
    padding-block: 0;
  }

  .training-projects__toolbar-reset {
    flex: 0 0 auto;
  }
}

@media (max-width: 599px) {
  .training-projects__title {
    font-size: 18px;
  }

  .training-projects__filter-surface,
  .training-projects__table-surface {
    border-radius: var(--sm-radius, 8px);
  }

  .training-projects__status-chips {
    margin-inline: -4px;
    padding-inline: 4px;
  }

  .training-projects__status-chip {
    min-height: 36px;
    padding-inline: 11px;
  }

  .training-projects__mobile-card-main {
    padding-inline: 0;
  }
}
</style>
