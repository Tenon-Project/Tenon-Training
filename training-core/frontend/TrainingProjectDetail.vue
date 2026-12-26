<template>
  <v-container fluid class="training-project-detail">
    <ProjectDetailHero
      :project="project"
      :owner-label="ownerLabel"
      :created-at="formatTime(project?.created_at)"
      :members="memberPreviews"
      :member-count="memberTotal"
      :member-read-state="memberReadState"
      :status-label="projectStatusLabel"
      :status-color="projectStatusColor"
      :can-manage-project="canManageProject"
      :loading="loadingProject"
      :section-label="activeSectionLabel"
      @back="router.push('/plugins/training-core/projects')"
      @open-settings="openProjectSettings"
      @refresh="refreshProject"
      @remove="confirmDelete = true"
    >
      <template #primary>
        <ProjectJobLauncher
          v-if="!loadingProject && project && sameUuid(project.id, projectId)"
          :key="projectId"
          :project-id="projectId"
          :can-create="canCreateExperiment"
          @create="creatingExp = true"
        />
      </template>
      <template #tools>
        <ProjectToolsMenu :project-id="project?.id || ''" :readable="canOpenCode && !loadingProject" :can-manage="canManageProject" @remove="confirmDelete = true" />
      </template>
    </ProjectDetailHero>

    <TrainingLoadState
      v-if="loadError && !project"
      surface
      class="mb-3"
      :title="loadError"
      :loading="loadingProject"
      @retry="load"
    />

    <section v-else class="training-project-detail__surface" :class="{ 'training-project-detail__surface--jobs': activeTab === 'jobs' }" :aria-busy="loadingProject">
      <v-progress-linear v-if="loadingProject" indeterminate height="2" color="primary" :aria-label="t('training_core.common.loading', '加载中...')" />
      <v-tabs
        hide-slider
        density="compact"
        class="training-project-detail__tabs"
        :model-value="activeTab"
        :disabled="loadingProject || !project"
        color="primary"
        align-tabs="start"
        show-arrows
        @update:model-value="selectProjectTab"
      >
        <v-tab :rounded="0" :ripple="false" value="overview">
          <v-icon start size="18">mdi-view-dashboard-outline</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.overview', '概览') }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" v-if="canReadExperiments" value="experiments">
          <v-icon start size="18">mdi-flask-outline</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.experiments', '实验') }}</span>
          <span v-if="experimentTotal" class="training-project-detail__tab-count">{{ experimentTotal }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" v-if="canReadJobs" value="jobs">
          <v-icon start size="18">mdi-play-circle-outline</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.jobs', '训练任务') }}</span>
          <span v-if="jobCount" class="training-project-detail__tab-count">{{ jobCount }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" v-if="canReadDatasets" value="datasets">
          <v-icon start size="18">mdi-database-outline</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.datasets', '数据集') }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" v-if="canReadEnvPresets" value="env-presets">
          <v-icon start size="18">mdi-package-variant</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.envPresets', '环境预设') }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" value="code">
          <v-icon start size="18">mdi-source-branch</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.code', '代码') }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" value="members">
          <v-icon start size="18">mdi-account-group-outline</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.members', '成员') }}</span>
          <span v-if="memberTotal" class="training-project-detail__tab-count">{{ memberTotal }}</span>
        </v-tab>
        <v-tab :rounded="0" :ripple="false" value="settings">
          <v-icon start size="18">mdi-cog-outline</v-icon>
          <span>{{ t('training_core.projectDetail.tabs.settings', '设置') }}</span>
        </v-tab>
      </v-tabs>
      <v-divider class="ma-0" />
      <v-window :model-value="activeTab" :touch="false" @update:model-value="selectProjectTab">
        <v-window-item value="overview" eager :transition="false" :reverse-transition="false">
          <div class="training-project-detail__overview">
            <ProjectOverview
              :project-id="projectId"
              :can-read-datasets="canReadDatasets"
              :experiments="overviewExperiments"
              :experiment-total="experimentTotal"
              :experiment-read-state="experimentReadState"
              :jobs="overviewJobs"
              :job-total="jobCount"
              :job-read-state="jobReadState"
              :dataset-version-count="datasetVersionCount"
              :dataset-read-state="datasetReadState"
              :member-count="memberTotal"
              :code-read-state="codeReadState"
              :code-loading="summary.codeLoading.value"
              :member-read-state="memberReadState"
              :member-loading="summary.memberLoading.value"
              :repositories="repositories"
              :default-resource-pool="project?.default_resource_pool ?? null"
              :can-open-code="canOpenCode"
              :can-manage-project="canManageProject"
              :can-create-experiment="canCreateExperiment"
              :loading="loadingProject || overviewLoading"
              @open-experiment="openExperiment"
              @open-job="openJob"
              @open-code="openCodeManager"
              @create-experiment="creatingExp = true"
              @retry-code="summary.loadCode"
              @retry-members="summary.loadMembers"
              @open-tab="activeTab = $event"
            />
          </div>
        </v-window-item>

        <!-- 实验 -->
        <v-window-item v-if="canReadExperiments" value="experiments" eager :transition="false" :reverse-transition="false">
          <div class="training-project-detail__panel">
            <section class="training-project-detail__catalog">
              <header class="training-project-detail__tab-header training-project-detail__catalog-header">
                <div class="training-project-detail__tab-title">
                  <h2>{{ t('training_core.projectDetail.experiments.title', '实验列表') }}</h2>
                  <span v-if="experimentReadState === 'available'" class="training-project-detail__count-badge">{{ experimentTotal }}</span>
                </div>
                <div class="training-project-detail__tab-actions">
                  <v-btn-toggle v-model="expViewMode" mandatory density="compact" variant="outlined" class="training-view-toggle">
                    <v-btn value="cards" size="small" icon="mdi-view-grid-outline" :title="t('training_core.common.viewMode.cards', '卡片视图')" :aria-label="t('training_core.common.viewMode.cards', '卡片视图')" />
                    <v-btn value="table" size="small" icon="mdi-format-list-bulleted" :title="t('training_core.common.viewMode.table', '列表视图（支持批量操作）')" :aria-label="t('training_core.common.viewMode.table', '列表视图（支持批量操作）')" />
                  </v-btn-toggle>
                  <v-btn
                    v-if="canCreateExperiment"
                    color="primary"
                    variant="flat"
                    rounded="lg"
                    prepend-icon="mdi-plus"
                    size="small"
                    :disabled="loadingProject || !project"
                    @click="creatingExp = true"
                  >
                    {{ t('training_core.projectDetail.experiments.actions.create', '新建实验') }}
                  </v-btn>
                </div>
              </header>
              <div class="training-project-detail__catalog-data" :class="{ 'training-project-detail__surface-panel': expViewMode === 'table' }">
              <ProjectActivityTable kind="experiments" :view-mode="expViewMode" :items="experiments" :read-state="experimentReadState" :loading="loadingProject || experimentPage.loading.value" :time="formatTime"
                :job-readable="canReadJobs" :can-delete-experiment="canDeleteExperiment" :deleting-id="deletingExperimentId" :batch-busy="batchBusy"
                :total="experimentTotal" :page="experimentPage.page.value" :page-size="experimentPage.pageSize.value" :sort-by="experimentPage.sortBy.value" :descending="experimentPage.descending.value"
                @change="changeExperimentPage" @details="openExperiment" @delete="onDeleteExperiment" @batch-delete-experiments="onBatchDeleteExperiments" @retry="load">
                <template #empty-action>
                  <v-btn v-if="canCreateExperiment" class="mt-2" size="small" color="primary" variant="flat" rounded="lg" prepend-icon="mdi-plus" :disabled="loadingProject || !project" @click="creatingExp = true">
                    {{ t('training_core.projectDetail.experiments.actions.createFirst', '创建第一个实验') }}
                  </v-btn>
                </template>
              </ProjectActivityTable>
              </div>
            </section>
          </div>
        </v-window-item>

        <v-window-item v-if="canReadJobs" value="jobs" eager :transition="false" :reverse-transition="false">
          <div class="training-project-detail__panel">
            <section class="training-project-detail__surface-panel">
              <header class="training-project-detail__tab-header">
                <div class="training-project-detail__tab-title">
                  <h2>{{ t('training_core.projectDetail.jobs.title', '训练任务') }}</h2>
                  <span v-if="jobReadState === 'available' && jobCount !== null" class="training-project-detail__count-badge">{{ jobCount }}</span>
                </div>
              </header>
              <ProjectActivityTable kind="jobs" :items="jobs" :read-state="jobReadState" :loading="loadingProject || jobPage.loading.value" :time="formatTime"
                :experiment-readable="canReadExperiments" :can-batch-cancel-jobs="canCancelJobs" :can-batch-delete-jobs="canDeleteJobs" :batch-busy="batchBusy"
                :total="jobCount" :page="jobPage.page.value" :page-size="jobPage.pageSize.value" :sort-by="jobPage.sortBy.value" :descending="jobPage.descending.value"
                @change="changeJobPage" @details="openJob" @locate-experiment="openJobExperiment" @batch-cancel-jobs="onBatchCancelJobs" @batch-delete-jobs="onBatchDeleteJobs" @retry="load" />
            </section>
          </div>
        </v-window-item>

        <!-- 数据集（嵌入页面） -->
        <v-window-item v-if="canReadDatasets" value="datasets" eager :transition="false" :reverse-transition="false">
          <div v-if="visitedPanels.has('datasets') && project" class="training-project-detail__panel">
            <TrainingDatasetList ref="datasetPanel" :key="projectId" :active="activeTab === 'datasets'" embedded />
          </div>
        </v-window-item>

        <!-- 环境预设（嵌入页面） -->
        <v-window-item v-if="canReadEnvPresets" value="env-presets" eager :transition="false" :reverse-transition="false">
          <div v-if="visitedPanels.has('env-presets') && project" class="training-project-detail__panel">
            <TrainingEnvPresetList ref="envPresetPanel" :key="projectId" :active="activeTab === 'env-presets'" embedded />
          </div>
        </v-window-item>

        <v-window-item value="code" eager :transition="false" :reverse-transition="false">
          <div v-if="canOpenCode && codeVisited" class="training-project-detail__panel">
            <ProjectCodeWorkspace v-if="canOpenCode && codeVisited" ref="codePanel" :project-id="projectId" :active="activeTab === 'code'" @changed="refreshCodeSummary" />
          </div>
        </v-window-item>

        <!-- 成员 -->
        <v-window-item value="members" eager :transition="false" :reverse-transition="false">
          <div v-if="visitedPanels.has('members') && project" class="training-project-detail__panel">
            <section class="training-project-detail__surface-panel">
              <ProjectMembers ref="membersPanel" :active="activeTab === 'members'" :project-id="projectId" :project="project" :can-manage="canManageProject" />
            </section>
          </div>
        </v-window-item>

        <!-- 设置 -->
        <v-window-item value="settings" eager :transition="false" :reverse-transition="false">
          <div v-if="visitedPanels.has('settings') && project" class="training-project-detail__panel">
            <section class="training-project-detail__surface-panel">
              <ProjectSettingsPanel
                :project-id="projectId"
                :project-readable="canOpenCode"
                :loading="loadingProject"
                :active="activeTab === 'settings'"
                :can-manage-resource-pool="canManageProject"
                :resource-pool-binding="project?.default_resource_pool ?? null"
                :can-manage-webhooks="canManageWebhooks"
                :can-read-secrets="canReadSecrets"
                :can-write-secrets="canWriteSecrets"
                @resource-pool-updated="updateResourcePoolBinding"
              >
                <template #resources>
                  <form v-if="canEditThreshold" class="training-project-detail__threshold" @submit.prevent="saveThreshold">
                    <v-text-field
                      v-model="thresholdDraft" inputmode="decimal" variant="outlined" density="compact"
                      :label="t('training_core.projectDetail.meta.agentThreshold')"
                      :hint="t('training_core.projectDetail.meta.thresholdHint')" persistent-hint
                      :error-messages="thresholdValid ? [] : [t('training_core.projectDetail.meta.thresholdInvalid')]"
                      :disabled="savingThreshold || loadingProject" data-test="project-agent-threshold"
                    />
                    <v-btn type="submit" color="primary" :loading="savingThreshold"
                      :disabled="!thresholdValid || loadingProject || !thresholdChanged" data-test="save-agent-threshold">
                      {{ t('training_core.common.actions.save', '保存') }}
                    </v-btn>
                  </form>
                  <TrainingProjectPoolConfig
                    v-if="canManageProject"
                    :key="projectId"
                    :project="project"
                    @updated="refreshProject"
                  />
                </template>
              </ProjectSettingsPanel>
            </section>
          </div>
        </v-window-item>
      </v-window>
    </section>

    <TrainingExperimentFormDialog
      v-if="canCreateExperiment && creatingExp"
      v-model="creatingExp"
      v-model:form="expForm"
      :project-id="projectId"
      :submitting="creatingExpLoading"
      @submit="onCreateExp"
    />

    <TrainingProjectDeleteDialog
      v-if="confirmDelete"
      v-model="confirmDelete"
      :deleting="deleting"
      :project-name="project?.name"
      :project-id="projectId"
      :preview-refresh="deletePreviewRefresh"
      :result="lastDeleteResult"
      @confirm="onDelete"
    />
  </v-container>
</template>

<script setup lang="ts">
import TrainingProjectPoolConfig from './TrainingProjectPoolConfig.vue'
import { ref, computed, defineAsyncComponent, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ProjectDetailHero from './components/ProjectDetailHero.vue'
import ProjectJobLauncher from './components/ProjectJobLauncher.vue'
import ProjectToolsMenu from './components/ProjectToolsMenu.vue'
import ProjectPanelPlaceholder from './components/ProjectPanelPlaceholder.vue'
const ProjectCodeWorkspace = defineAsyncComponent({ loader: () => import('./components/ProjectCodeWorkspace.vue'), loadingComponent: ProjectPanelPlaceholder, errorComponent: ProjectPanelPlaceholder, delay: 0 })
import ProjectOverview from './components/ProjectOverview.vue'
const ProjectMembers = defineAsyncComponent({ loader: () => import('./components/ProjectMembers.vue'), loadingComponent: ProjectPanelPlaceholder, errorComponent: ProjectPanelPlaceholder, delay: 0 })
const ProjectSettingsPanel = defineAsyncComponent({ loader: () => import('./components/ProjectSettingsPanel.vue'), loadingComponent: ProjectPanelPlaceholder, errorComponent: ProjectPanelPlaceholder, delay: 0 })
import type { ProjectResourcePoolBinding } from './composables/projectResourcePool.ts'
import type { UserIdentitySnapshot } from './components/UserIdentity.vue'
import ProjectActivityTable from './components/ProjectActivityTable.vue'
import TrainingLoadState from './components/TrainingLoadState.vue'
const TrainingExperimentFormDialog = defineAsyncComponent(() => import('./TrainingExperimentFormDialog.vue'))
const TrainingProjectDeleteDialog = defineAsyncComponent(() => import('./TrainingProjectDeleteDialog.vue'))
const TrainingDatasetList = defineAsyncComponent({ loader: () => import('./TrainingDatasetList.vue'), loadingComponent: ProjectPanelPlaceholder, errorComponent: ProjectPanelPlaceholder, delay: 0 })
const TrainingEnvPresetList = defineAsyncComponent({ loader: () => import('./TrainingEnvPresetList.vue'), loadingComponent: ProjectPanelPlaceholder, errorComponent: ProjectPanelPlaceholder, delay: 0 })
import { trainingApiErrorMessage, trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { approvedProjectDeletion, useProjectDeletion, type ProjectDeletionSubmission } from './composables/useProjectDeletion.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { canLocateJobExperiment, canOpenProjectActivity } from './composables/projectActivityNavigation.ts'
import { useProjectActivityPage } from './composables/useProjectActivityPage.ts'
import { parseProjectExperiment, parseProjectJob } from './composables/projectActivityPages.ts'
import { parseProjectActivityQuery, projectActivityQuery, type ProjectActivityOptions } from './composables/projectActivityQuery.ts'
import type { TrainingExperimentDetailItem as TrainingExperimentItem } from './types/experimentDetail.ts'
import { sameUuid } from './utils/uuid.ts'
import { useProjectSummary } from './composables/useProjectSummary.ts'
import { useTrainingRealtimeStream } from './composables/useTrainingRealtimeStream.ts'
import { standardUuid } from './utils/uuid.ts'
import { parseProjectActivityStatus, projectActivityStatusLabel, type ProjectActivityStatus, type ProjectJobStatusCounts } from './composables/projectSummaryParsers.ts'
import { loadDatasetList } from './composables/loadDatasetList.ts'
import { useTrainingViewMode } from './composables/useTrainingViewMode.ts'
import { useDeleteApproval } from './composables/useDeleteApproval.ts'

interface TrainingProjectDetailItem {
  id: string
  name: string
  slug?: string
  description?: string
  owner_user_id?: number
  budget_source_user_id?: number
  budget_source_username?: string
  over_committed?: boolean
  pool_total_gpu_hours?: string
  pool_used_gpu_hours?: string
  pool_reserved_gpu_hours?: string
  pool_remaining_gpu_hours?: string
  group_id?: number | null
  archived?: boolean
  job_status_counts: ProjectJobStatusCounts | null
  project_status?: ProjectActivityStatus | null
  default_image?: string
  agent_auto_approve_threshold_gpu_hours?: string | null
  default_resource_pool?: {
    slug: string
    name: string
  } | null
  created_by_id?: number | null
  created_by?: UserIdentitySnapshot | null
  current_user_role?: string
  can_manage_project?: boolean
  member_count?: number
  created_at?: string | null
  updated_at?: string | null
}

interface TrainingExperimentFormModel {
  name: string
  description: string
  git_repo?: string
  git_commit_sha?: string
}


interface DeleteProjectResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
  reason?: string
}

interface DeleteExperimentResult {
  deleted?: boolean
  state?: string
  approval_id?: string | number
  reason?: string
}





const route = useRoute()
const router = useRouter()
const { apiCall, confirm, showSuccess, showInfo, showError, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()
const projectId = computed(() => trainingRouteParam(route, 'projectId'))
const canReadExperiments = computed(() => hasPermission('plugin.training-core.experiment.read'))
const canReadJobs = computed(() => hasPermission('plugin.training-core.job.read'))
const experimentPage = useProjectActivityPage({ projectId, permitted: canReadExperiments, parseItem: parseProjectExperiment,
  endpoint: (id, page, pageSize, sortBy, sortDesc) => trainingEndpoints.projects.experiments(id, { page, pageSize, ...(sortBy ? { sortBy, sortDesc } : {}) }) })
const jobPage = useProjectActivityPage({ projectId, permitted: canReadJobs, parseItem: parseProjectJob,
  endpoint: (id, page, pageSize, sortBy, sortDesc) => trainingEndpoints.jobs.list({ project_id: id, page, pageSize, ...(sortBy ? { sortBy: sortBy === 'name' ? 'entrypoint' : sortBy, sortDesc } : {}) }) })
const { items: experiments, preview: overviewExperiments, readState: experimentReadState } = experimentPage
const { items: jobs, preview: overviewJobs, total: jobCount, readState: jobReadState } = jobPage
const experimentTotal = computed(() => experimentPage.total.value ?? 0)

const project = ref<TrainingProjectDetailItem | null>(null)
const summary = useProjectSummary({ projectId, ready: computed(() => Boolean(hasPermission('plugin.training-core.project.read') && project.value && sameUuid(project.value.id, projectId.value))) })
const { repositories, members: memberPreviews, codeState: codeReadState, memberState: memberReadState } = summary
const datasetVersionCount = ref<number | null>(null)
const datasetReadState = ref<'available' | 'forbidden' | 'error'>('forbidden')
const activeTab = ref(normalizeProjectTab(route.query.tab))
const visitedPanels = ref(new Set([activeTab.value]))
const codePanel = ref<{ refresh: () => Promise<void> } | null>(null)
const datasetPanel = ref<{ refresh: () => Promise<void> } | null>(null)
const envPresetPanel = ref<{ refresh: () => Promise<void> } | null>(null)
const membersPanel = ref<{ refresh: () => Promise<void> } | null>(null)
const codeVisited = ref(false)
const dirtyPanels = new Set<string>()
watch(activeTab, tab => {
  visitedPanels.value.add(tab)
  if (!dirtyPanels.has(tab)) return
  dirtyPanels.delete(tab)
  if (tab === 'datasets') void datasetPanel.value?.refresh()
  else if (tab === 'env-presets') void envPresetPanel.value?.refresh()
  else if (tab === 'members') void membersPanel.value?.refresh()
  else if (tab === 'code') void codePanel.value?.refresh()
})
const activeSectionLabel = computed(() => t(`training_core.projectDetail.tabs.${activeTab.value === 'env-presets' ? 'envPresets' : activeTab.value}`))

function refreshProject(): void {
  void load(true)
  if (activeTab.value === 'code') void codePanel.value?.refresh()
}
function refreshCodeSummary(id: string): void {
  if (canOpenCode.value && sameUuid(id, projectId.value)) void summary.loadCode()
}
const loadingProject = ref(false)
/** 概览统计与最近活动是否仍在加载；避免把「未就绪」误显示成「暂无读取权限」。 */
const overviewLoading = ref(true)
const creatingExp = ref(false)
const creatingExpLoading = ref(false)
const confirmDelete = ref(false)
const deleting = ref(false)
const lastDeleteResult = ref<DeleteProjectResult | null>(null)
const deletingExperimentId = ref('')
const projectDeletion = useProjectDeletion()
const deletePreviewRefresh = ref(0)
let experimentDeleteTokens: Record<string, string> = {}
const loadError = ref('')
let projectReadGeneration = 0
let projectReadController: AbortController | null = null
let destroyed = false
let writeScope = 0
let experimentIntent: { projectId: string; payload: string; key: string } | null = null

const defaultExpForm = (): TrainingExperimentFormModel => ({
  name: '',
  description: '',
})
const expForm = ref<TrainingExperimentFormModel>(defaultExpForm())

const canManageProject = computed(() => (
  Boolean(project.value?.can_manage_project)
  && !project.value?.archived
  && hasPermission('plugin.training-core.project.admin')
))
const canCreateExperiment = computed(() => hasPermission('plugin.training-core.experiment.write'))
const canReadDatasets = computed(() => hasPermission('plugin.training-core.dataset.read'))
const canReadEnvPresets = computed(() => hasPermission('plugin.training-core.env.read'))
function mayDeleteExperiment() {
  return Boolean(project.value?.can_manage_project) && hasPermission('plugin.training-core.experiment.read')
    && hasPermission('plugin.training-core.experiment.write')
}
const canDeleteExperiment = computed(mayDeleteExperiment)
const canCancelJobs = computed(() => canReadJobs.value && hasPermission('plugin.training-core.job.cancel'))
const canDeleteJobs = computed(() => canReadJobs.value && Boolean(project.value?.can_manage_project) && hasPermission('plugin.training-core.job.delete'))
const expViewMode = useTrainingViewMode('project-experiments', 'cards')
const batchBusy = ref(false)
let batchGeneration = 0
watch([activeTab, projectId, canCancelJobs, canDeleteJobs, canDeleteExperiment], () => { batchGeneration++; batchBusy.value = false }, { flush: 'sync' })
const batchApproval = useDeleteApproval()
const canOpenCode = computed(() => Boolean(hasPermission('plugin.training-core.project.read') && project.value && sameUuid(project.value.id, projectId.value)))
watch([activeTab, canOpenCode, projectId], ([tab, readable], previous) => {
  if (!readable || (previous && previous[2] !== projectId.value)) codeVisited.value = false
  if (readable && tab === 'code') codeVisited.value = true
}, { immediate: true, flush: 'sync' })
const memberTotal = computed(() => memberReadState.value === 'available' ? memberPreviews.value.length : null)
const projectActivityStatus = computed(() => canReadJobs.value ? parseProjectActivityStatus(project.value?.project_status) : null)
const projectStatusLabel = computed(() => {
  if (project.value?.archived) return t('training_core.projectDetail.states.archived', '已归档')
  if (project.value?.over_committed) return t('training_core.projects.status.overCommitted', '资源额度超额')
  return projectActivityStatusLabel(projectActivityStatus.value, t)
})
const projectStatusColor = computed<'success' | 'info' | 'warning' | 'error' | 'muted'>(() => {
  if (project.value?.archived) return 'muted'
  if (project.value?.over_committed) return 'warning'
  if (projectActivityStatus.value === 'running') return 'success'
  if (projectActivityStatus.value === 'error') return 'error'
  return 'muted'
})
const canReadSecrets = computed(() => hasPermission('plugin.training-core.secret.read'))
const canWriteSecrets = computed(() => hasPermission('plugin.training-core.secret.write') && Boolean(project.value?.can_manage_project))
const canManageWebhooks = computed(() => (
  Boolean(project.value?.can_manage_project)
  && hasPermission('plugin.training-core.project.admin')
))

function formatTime(v: string | null | undefined): string {
  if (!v) return t('training_core.common.empty', '—')
  try {
    const d = new Date(v)
    if (isNaN(d.getTime())) return v
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  } catch { return String(v) }
}

const ownerLabel = computed(() => {
  const owner = project.value?.created_by
  const fallback = t('training_core.userIdentity.fallback', '未知用户')
  if (!owner) return fallback
  return owner.display_name || owner.displayName || owner.real_name || owner.realName || owner.username || owner.userName || fallback
})

function deleteStateLabel(state: string | null | undefined): string {
  const labels: Record<string, { key: string; fallback: string }> = {
    pending: { key: 'submitted', fallback: '已提交' },
    submitted: { key: 'submitted', fallback: '已提交' },
    pending_approval: { key: 'pendingApproval', fallback: '等待审批' },
    pending_approval_unavailable: { key: 'approvalUnavailable', fallback: '审批暂不可用' },
    approved: { key: 'approved', fallback: '审批已通过' },
    denied: { key: 'denied', fallback: '审批已拒绝' },
    expired: { key: 'expired', fallback: '确认已失效' },
    deleted: { key: 'deleted', fallback: '已删除' },
  }
  const entry = labels[String(state || '')]
  return entry
    ? t(`training_core.projectDelete.states.${entry.key}`, entry.fallback)
    : t('training_core.projectDelete.states.submitted', '已提交')
}

function openCodeManager() {
  openCodePage()
}

function openCodePage() {
  if (!canOpenCode.value) return
  selectProjectTab('code')
}

function openProjectSettings() {
  if (!canManageProject.value) return
  void router.push({ query: { ...route.query, tab: 'settings', settingsGroup: 'resources' } })
}

function normalizeProjectTab(value: unknown): string {
  return value === 'experiments'
    || value === 'jobs'
    || value === 'datasets'
    || value === 'env-presets'
    || value === 'code'
    || value === 'members'
    || value === 'settings'
    ? String(value)
    : 'overview'
}

function accessibleProjectTab(value: unknown): string {
  const tab = normalizeProjectTab(value)
  if (!project.value) return tab
  if (tab === 'experiments' && !canReadExperiments.value) return 'overview'
  if (tab === 'jobs' && !canReadJobs.value) return 'overview'
  if (tab === 'datasets' && !canReadDatasets.value) return 'overview'
  if (tab === 'env-presets' && !canReadEnvPresets.value) return 'overview'
  return tab
}

function selectProjectTab(value: unknown): void {
  const tab = accessibleProjectTab(value)
  if (tab === activeTab.value || !project.value) return
  void router.push({ query: tab === 'overview' ? {} : { tab } })
}

function openExperiment(experimentId: string) {
  if (!canOpenProjectActivity({ id: experimentId, projectId: projectId.value, items: [...experiments.value, ...overviewExperiments.value],
    permitted: canReadExperiments.value, loading: loadingProject.value, readState: experimentReadState.value })) return
  router.push(`/plugins/training-core/experiments/${experimentId}`)
}

function openJob(jobId: string) {
  if (!canOpenProjectActivity({ id: jobId, projectId: projectId.value, items: [...jobs.value, ...overviewJobs.value],
    permitted: canReadJobs.value, loading: loadingProject.value, readState: jobReadState.value })) return
  router.push(`/plugins/training-core/jobs/${jobId}`)
}

function openJobExperiment(experimentId: string) {
  if (!canLocateJobExperiment({
    experimentId,
    jobs: jobs.value,
    permitted: canReadJobs.value && canReadExperiments.value,
    loading: loadingProject.value || jobPage.loading.value,
    readState: jobReadState.value,
  })) return
  router.push(`/plugins/training-core/experiments/${experimentId}`)
}

/** 从实验列表直接发起删除审批；审批结果与详情页保持一致。 */
async function onDeleteExperiment(experimentId: string) {
  const pid = projectId.value
  if (destroyed || !pid || deletingExperimentId.value || !mayDeleteExperiment()) return
  const available = () => !loadingProject.value && !experimentPage.loading.value && experimentReadState.value === 'available'
  if (!available()) return
  const target = experiments.value.find(item => item.id === experimentId)
  if (!target) return
  const scope = writeScope
  const current = () => !destroyed && scope === writeScope && pid === projectId.value
    && mayDeleteExperiment()
  deletingExperimentId.value = experimentId
  try {
    if (!await confirm(
      t('training_core.common.confirmAction', '确认操作'),
      t('training_core.experimentDetail.confirm.delete', '确定删除实验 "{name}"？此操作不可恢复。', { name: target.name }),
    )) return
    if (!current() || !available() || !experiments.value.includes(target)) return
    const token = experimentDeleteTokens[experimentId]
    const payload = token ? { approval_token: token } : undefined
    const resp = await apiCall<DeleteExperimentResult>(
      c => c.post<DeleteExperimentResult>(trainingEndpoints.experiments.delete(experimentId), payload),
      { silent: true },
    )
    if (!current()) return
    if (resp?.state === 'expired' && resp.approval_id) {
      experimentDeleteTokens[experimentId] = `retry-delete-experiment:${resp.approval_id}`
      showError(t('training_core.projectDelete.result.expiredDescription', '确认已失效，请重新提交删除申请。'))
      return
    }
    if (!resp?.deleted) {
      if (resp?.state === 'pending_approval') showInfo(deleteStateLabel(resp.state))
      else showError(resp?.state ? deleteStateLabel(resp.state) : t('training_core.common.errors.unknown', '未知错误'))
      return
    }
    delete experimentDeleteTokens[experimentId]
    showSuccess(t('training_core.experimentDetail.messages.deleted', '实验已删除'))
    await load()
  } catch (error) {
    if (current()) showError(trainingApiErrorMessage(error, t('training_core.common.errors.unknown', '未知错误')))
  } finally {
    if (scope === writeScope && deletingExperimentId.value === experimentId) deletingExperimentId.value = ''
  }
}

const batchCancellableStates = new Set(['queued', 'allocating', 'dispatching', 'running', 'pending_approval', 'blocked_no_runner', 'pending_approval_unavailable'])
const batchTerminalStates = new Set(['completed', 'failed', 'cancelled', 'preempted'])
function exactBatchTargets<T extends { id: string; project_id: string }>(ids: string[], rows: T[], pid: string, allowed: (row: T) => boolean): T[] | null {
  const unique = [...new Set(ids)]
  if (unique.length !== ids.length) return null
  const selected = unique.map(id => rows.find(row => sameUuid(row.id, id) && sameUuid(row.project_id, pid) && allowed(row)))
  return selected.every((row): row is T => Boolean(row)) ? selected : null
}

async function onBatchDeleteExperiments(ids: string[]) {
  const pid = projectId.value
  if (destroyed || !pid || batchBusy.value || !ids.length || !mayDeleteExperiment()) return
  const targets = exactBatchTargets(ids, experiments.value, pid, () => true)
  const scope = writeScope
  const generation = ++batchGeneration
  const current = () => !destroyed && generation === batchGeneration && scope === writeScope && pid === projectId.value && activeTab.value === 'experiments'
    && mayDeleteExperiment() && !loadingProject.value && !experimentPage.loading.value && experimentReadState.value === 'available'
  if (!targets || !current()) return
  batchBusy.value = true
  let deleted = 0, pendingApproval = 0, failed = 0
  try {
    if (!await confirm(t('training_core.common.confirmAction', '确认操作'),
      t('training_core.projectDetail.experiments.confirm.batchDelete', '确定删除已选中的 {count} 个实验？此操作不可恢复。', { count: targets.length }))
      || !current() || !targets.every(target => experiments.value.includes(target))) return
    for (const target of targets) {
      if (!current() || !experiments.value.includes(target)) break
      const id = target.id
      try {
        const token = experimentDeleteTokens[id]
        const resp = await apiCall<DeleteExperimentResult & { experiment_id?: string }>(
          c => c.post(trainingEndpoints.experiments.delete(id), token ? { approval_token: token } : undefined), { silent: true })
        if (!current()) break
        if (resp?.deleted === true && resp.state === 'deleted' && sameUuid(String(resp.experiment_id || ''), id)) {
          delete experimentDeleteTokens[id]
          deleted++
          continue
        }
        if (resp?.state === 'pending_approval' && resp.approval_id) {
          pendingApproval++
          await batchApproval.completed(id, resp, current)
          break
        }
        if (resp?.state === 'expired' && resp.approval_id) experimentDeleteTokens[id] = `retry-delete-experiment:${resp.approval_id}`
        failed++; break
      } catch { if (current()) failed++; break }
    }
    if (!current()) return
    if (deleted) showSuccess(t('training_core.projectDetail.experiments.messages.batchDeleted', '已删除 {count} 个实验', { count: deleted }))
    if (pendingApproval) showInfo(t('training_core.projectDetail.experiments.messages.batchPendingApproval', '{count} 个实验删除申请已提交，等待结果确认。', { count: pendingApproval }))
    if (failed) showError(t('training_core.projectDetail.experiments.messages.batchDeleteFailed', '{count} 个实验删除失败', { count: failed }))
    if (deleted || pendingApproval || failed) await load(true)
  } finally { if (generation === batchGeneration && scope === writeScope) batchBusy.value = false }
}

async function onBatchCancelJobs(ids: string[]) {
  const pid = projectId.value
  if (destroyed || !pid || batchBusy.value || !ids.length || !canCancelJobs.value) return
  const targets = exactBatchTargets(ids, jobs.value, pid, item => batchCancellableStates.has(item.state))
  const scope = writeScope
  const generation = ++batchGeneration
  const current = () => !destroyed && generation === batchGeneration && scope === writeScope && pid === projectId.value && activeTab.value === 'jobs'
    && canCancelJobs.value && !loadingProject.value && !jobPage.loading.value && jobReadState.value === 'available'
  if (!targets || !current()) return
  batchBusy.value = true
  let requested = 0, failed = 0
  try {
    if (!await confirm(t('training_core.common.confirmAction', '确认操作'),
      t('training_core.projectDetail.jobs.confirm.batchCancel', '确定取消已选中的 {count} 个训练任务？', { count: targets.length }))
      || !current() || !targets.every(target => jobs.value.includes(target))) return
    for (const target of targets) {
      if (!current() || !jobs.value.includes(target)) break
      try {
        const matching = (item: { id?: string; project_id?: string; experiment_id?: string; state?: string } | null) => Boolean(item
          && sameUuid(item.id || '', target.id) && sameUuid(item.project_id || '', pid)
          && sameUuid(item.experiment_id || '', target.experiment_id))
        const detail = await apiCall<{ id: string; project_id: string; experiment_id: string; state: string }>(
          c => c.get(trainingEndpoints.jobs.detail(target.id)), { silent: true })
        if (!current() || !jobs.value.includes(target)) break
        if (!matching(detail) || !batchCancellableStates.has(detail?.state || '')) { failed++; break }
        const resp = await apiCall<{ id: string; project_id: string; experiment_id: string; state: string }>(
          c => c.post(trainingEndpoints.jobs.cancel(target.id), {}), { silent: true })
        if (!current()) break
        if (!matching(resp) || ![...batchCancellableStates, ...batchTerminalStates].includes(resp?.state || '')) { failed++; break }
        requested++
      } catch { if (current()) failed++; break }
    }
    if (!current()) return
    if (requested) showSuccess(t('training_core.projectDetail.jobs.messages.batchCancelled', '已请求取消 {count} 个训练任务', { count: requested }))
    if (failed) showError(t('training_core.projectDetail.jobs.messages.batchCancelFailed', '{count} 个训练任务取消失败', { count: failed }))
    if (requested || failed) await load(true)
  } finally { if (generation === batchGeneration && scope === writeScope) batchBusy.value = false }
}

async function onBatchDeleteJobs(ids: string[]) {
  const pid = projectId.value
  if (destroyed || !pid || batchBusy.value || !ids.length || !canDeleteJobs.value) return
  const targets = exactBatchTargets(ids, jobs.value, pid, item => batchTerminalStates.has(item.state))
  const scope = writeScope
  const generation = ++batchGeneration
  const current = () => !destroyed && generation === batchGeneration && scope === writeScope && pid === projectId.value && activeTab.value === 'jobs'
    && canDeleteJobs.value && !loadingProject.value && !jobPage.loading.value && jobReadState.value === 'available'
  if (!targets || !current()) return
  batchBusy.value = true
  let deleted = 0, pendingApproval = 0, cleanup = 0, failed = 0
  try {
    if (!await confirm(t('training_core.common.confirmAction', '确认操作'),
      t('training_core.projectDetail.jobs.confirm.batchDelete', '确定删除已选中的 {count} 个训练任务记录？此操作不可恢复。', { count: targets.length }))
      || !current() || !targets.every(target => jobs.value.includes(target))) return
    for (const target of targets) {
      if (!current() || !jobs.value.includes(target)) break
      try {
        const detail = await apiCall<{ id: string; project_id: string; experiment_id: string; state: string; can_delete?: boolean }>(
          c => c.get(trainingEndpoints.jobs.detail(target.id)), { silent: true })
        if (!current() || !jobs.value.includes(target)) break
        if (!detail || !sameUuid(detail.id, target.id) || !sameUuid(detail.project_id, pid)
          || !sameUuid(detail.experiment_id, target.experiment_id) || !batchTerminalStates.has(detail.state) || detail.can_delete !== true) { failed++; break }
        type Receipt = { job_id?: string; deleted?: boolean; state?: string; approval_id?: string; storage_cleanup_pending?: boolean }
        const submit = () => apiCall<Receipt>(c => c.post(trainingEndpoints.jobs.delete(target.id), {
          confirm: true, ...batchApproval.payload(target.id),
        }), { silent: true })
        const bound = (receipt: Receipt | null) => Boolean(receipt && sameUuid(receipt.job_id || '', target.id))
        let result = await submit()
        if (!current()) break
        if (!bound(result)) { failed++; break }
        if (result?.deleted !== true && result?.state === 'pending_approval' && result.approval_id) {
          const approved = await batchApproval.completed(target.id, result, current)
          if (!current() || !jobs.value.includes(target)) break
          if (!approved) { pendingApproval++; break }
          result = await submit()
          if (!current()) break
        }
        if (!bound(result) || result?.deleted !== true || !['deleted','already_deleted'].includes(result.state || '')
          || typeof result.storage_cleanup_pending !== 'boolean') { failed++; break }
        deleted++
        if (result.storage_cleanup_pending) cleanup++
      } catch { if (current()) failed++; break }
    }
    if (!current()) return
    if (deleted) showSuccess(t('training_core.projectDetail.jobs.messages.batchDeleted', '已删除 {count} 个训练任务', { count: deleted }))
    if (cleanup) showInfo(t('training_core.jobDelete.cleanupPending', '任务已删除，专属数据正在后台清理'))
    if (pendingApproval) showInfo(t('training_core.projectDetail.jobs.messages.batchPendingApproval', '{count} 个训练任务删除申请已提交，等待结果确认。', { count: pendingApproval }))
    if (failed) showError(t('training_core.projectDetail.jobs.messages.batchDeleteFailed', '{count} 个训练任务删除失败', { count: failed }))
    if (deleted || pendingApproval || failed) await load(true)
  } finally { if (generation === batchGeneration && scope === writeScope) batchBusy.value = false }
}

function errorMessage(err: unknown, fallback: string): string {
  const status = errorStatus(err)
  if (status === 403) return t('training_core.projectDetail.messages.forbidden', '当前账号无权访问此项目')
  if (status === 404) return t('training_core.projectDetail.messages.notFound', '项目不存在或已被删除')
  if (status !== null && status >= 500) return t('training_core.projectDetail.messages.serviceUnavailable', '训练服务暂时不可用，请稍后重试')
  return fallback
}

function errorStatus(err: unknown): number | null {
  if (!isRecord(err)) return null
  const response = err.response
  if (isRecord(response) && typeof response.status === 'number') return response.status
  return typeof err.status === 'number' ? err.status : null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function changeExperimentPage(value: ProjectActivityOptions): void {
  if (!loadingProject.value && project.value && canReadExperiments.value) void router.push({ query: { tab: 'experiments', ...projectActivityQuery(value) } })
}
function changeJobPage(value: ProjectActivityOptions): void {
  if (!loadingProject.value && project.value && canReadJobs.value) void router.push({ query: { tab: 'jobs', ...projectActivityQuery(value, 'jobs') } })
}

async function load(retainProject = false, background = false) {
  const pid = projectId.value
  if (destroyed || !pid) {
    if (!background) overviewLoading.value = false
    return
  }
  projectReadController?.abort()
  const generation = ++projectReadGeneration, controller = new AbortController()
  projectReadController = controller
  const permissions = [canReadExperiments.value, canReadJobs.value, canReadDatasets.value]
  const current = () => !destroyed && generation === projectReadGeneration && pid === projectId.value
    && permissions.every((value, index) => value === [canReadExperiments.value, canReadJobs.value, canReadDatasets.value][index])
  if (!background) {
    loadingProject.value = true
    overviewLoading.value = true
    loadError.value = ''
  }
  if (retainProject !== true || !project.value || !sameUuid(project.value.id, pid)) {
    project.value = null
    experimentPage.reset(); jobPage.reset()
    summary.reset()
    datasetVersionCount.value = null; datasetReadState.value = 'forbidden'
  }
  try {
    const proj = await apiCall<TrainingProjectDetailItem>(
      c => c.get<TrainingProjectDetailItem>(trainingEndpoints.projects.detail(pid), { signal: controller.signal }),
      { silent: true },
    )
    if (!current()) return
    if (!proj || !sameUuid(proj.id, pid)) throw new Error('Invalid project scope')
    project.value = proj
    const expOptions = activeTab.value === 'experiments' ? parseProjectActivityQuery(route.query, 'experiments') : { page: 1, pageSize: experimentPage.pageSize.value, sortBy: '', descending: false }
    void loadOverviewResources(pid, current, expOptions, background)
  } catch (err: unknown) {
    if (!current() || background) return
    project.value = null
    overviewLoading.value = false
    loadError.value = errorMessage(err, t('training_core.projectDetail.messages.loadFailed', '项目加载失败'))
  } finally {
    if (current() && !background) loadingProject.value = false
  }
}

async function loadOverviewResources(pid: string, current: () => boolean, expOptions: ProjectActivityOptions, background = false) {
  try {
    const codeRequest = summary.loadCode()
    const memberRequest = summary.loadMembers()
    const experimentRequest = experimentPage.load(expOptions.page, expOptions.pageSize, expOptions.sortBy, expOptions.descending, background)
    const jobOptions = activeTab.value === 'jobs' ? parseProjectActivityQuery(route.query, 'jobs') : { page: 1, pageSize: jobPage.pageSize.value, sortBy: '', descending: false }
    const jobRequest = jobPage.load(jobOptions.page, jobOptions.pageSize, jobOptions.sortBy, jobOptions.descending, background)
    const datasetRequest = canReadDatasets.value
      ? loadDatasetList(apiCall, pid, current).then(datasets => datasets.reduce((total, dataset) => total + dataset.version_count, 0))
        .then((count) => ({ count, error: null as unknown }))
        .catch((error: unknown) => ({ count: null, error }))
      : Promise.resolve({ count: null, error: null as unknown })
    const [, , , , datasetList] = await Promise.all([
      codeRequest,
      memberRequest,
      experimentRequest,
      jobRequest,
      datasetRequest,
    ])
    if (!current()) return
    if (!canReadDatasets.value || trainingApiErrorStatus(datasetList.error) === 403) {
      datasetVersionCount.value = null
      datasetReadState.value = 'forbidden'
    } else if (datasetList.error) {
      datasetVersionCount.value = null
      datasetReadState.value = 'error'
    } else {
      datasetVersionCount.value = datasetList.count
      datasetReadState.value = 'available'
    }
  } finally {
    if (current()) overviewLoading.value = false
  }
}

const canEditThreshold = computed(() => canManageProject.value && canOpenCode.value && hasPermission('plugin.training-core.project.write'))
const savedThreshold = computed(() => project.value?.agent_auto_approve_threshold_gpu_hours ?? null)
const thresholdDraft = ref('')
const savingThreshold = ref(false)
const thresholdValid = computed(() => /^(?:\d{1,12}(?:\.\d{1,6})?)?$/.test(thresholdDraft.value.trim()))
const thresholdChanged = computed(() => thresholdDraft.value.trim() !== (savedThreshold.value ?? ''))
let thresholdGeneration = 0
watch([projectId, savedThreshold, canEditThreshold], () => {
  thresholdGeneration++
  savingThreshold.value = false
  thresholdDraft.value = canEditThreshold.value ? savedThreshold.value ?? '' : ''
}, { immediate: true })

async function saveThreshold(): Promise<void> {
  if (!canEditThreshold.value || savingThreshold.value || loadingProject.value || !thresholdValid.value || !thresholdChanged.value) return
  const id = projectId.value
  const generation = ++thresholdGeneration
  const current = () => !destroyed && generation === thresholdGeneration && id === projectId.value && canEditThreshold.value
  const payload = {
    agent_auto_approve_threshold_gpu_hours: thresholdDraft.value.trim() || null,
    expected_agent_threshold: savedThreshold.value,
  }
  savingThreshold.value = true
  try {
    const result = await apiCall<TrainingProjectDetailItem>(c => c.post<TrainingProjectDetailItem>(
      trainingEndpoints.projects.update(id), payload,
    ), { silent: true })
    if (!current() || !project.value) return
    if (!result || !sameUuid(result.id, id) || result.agent_auto_approve_threshold_gpu_hours === undefined) {
      showError(t('training_core.common.errors.unknown', '未知错误'))
      return
    }
    project.value = { ...project.value, agent_auto_approve_threshold_gpu_hours: result.agent_auto_approve_threshold_gpu_hours }
    thresholdDraft.value = result.agent_auto_approve_threshold_gpu_hours ?? ''
    showSuccess(t('training_core.projectDetail.meta.thresholdSaved'))
  } catch (error) {
    if (current()) showError(trainingApiErrorMessage(error, t('training_core.common.errors.unknown', '未知错误')))
  } finally {
    if (generation === thresholdGeneration) savingThreshold.value = false
  }
}

function updateResourcePoolBinding(binding: ProjectResourcePoolBinding | null): void {
  if (!canManageProject.value || !canOpenCode.value || !project.value) return
  project.value = { ...project.value, default_resource_pool: binding }
}



async function onCreateExp() {
  const pid = projectId.value
  if (destroyed || creatingExpLoading.value || !pid || !hasPermission('plugin.training-core.experiment.write') || !canOpenCode.value || !expForm.value.name?.trim()) return
  const scope = writeScope
  const current = () => !destroyed && scope === writeScope && pid === projectId.value
  const payload: TrainingExperimentFormModel = {
    name: expForm.value.name.trim(),
    description: expForm.value.description || '',
  }
  if (expForm.value.git_repo?.trim()) payload.git_repo = expForm.value.git_repo.trim()
  if (expForm.value.git_commit_sha?.trim()) payload.git_commit_sha = expForm.value.git_commit_sha.trim()
  creatingExpLoading.value = true
  try {
    const fingerprint = JSON.stringify(payload)
    if (!experimentIntent || experimentIntent.projectId !== pid || experimentIntent.payload !== fingerprint) {
      experimentIntent = { projectId: pid, payload: fingerprint, key: `ui-experiment-${pid}-${crypto.randomUUID()}` }
    }
    const idempotencyKey = experimentIntent.key
    await apiCall<TrainingExperimentItem>(c => c.post<TrainingExperimentItem>(
      trainingEndpoints.projects.createExperiment(pid),
      payload,
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ), { silent: true })
    if (!current() || !hasPermission('plugin.training-core.experiment.write') || !canOpenCode.value) return
    experimentIntent = null
    showSuccess(t('training_core.projectDetail.experiments.messages.created', '实验已创建'))
    creatingExp.value = false
    expForm.value = defaultExpForm()
    await load()
  } catch (error) {
    if (current() && hasPermission('plugin.training-core.experiment.write') && canOpenCode.value) {
      showError(trainingApiErrorMessage(error, t('training_core.common.errors.unknown', '未知错误')))
    }
  }
  finally { if (current()) creatingExpLoading.value = false }
}

async function onDelete(payload: ProjectDeletionSubmission) {
  const pid = projectId.value
  if (destroyed || !payload?.preview_token || deleting.value || !pid || !hasPermission('plugin.training-core.project.admin') || !canManageProject.value || !canOpenCode.value) return
  const scope = writeScope
  const current = () => !destroyed && scope === writeScope && pid === projectId.value
  const authorized = () => current() && hasPermission('plugin.training-core.project.admin') && canManageProject.value && canOpenCode.value
  deleting.value = true
  try {
    const submitted = await projectDeletion.submit(pid, payload)
    if (!authorized()) return
    lastDeleteResult.value = submitted
    const result = await projectDeletion.resolve(pid, submitted, authorized)
    if (!result || !authorized()) return
    lastDeleteResult.value = result
    if (approvedProjectDeletion(result)) {
      if (result.deleted) showSuccess(t('training_core.projectDetail.messages.deleted', '项目已删除'))
      confirmDelete.value = false
      await router.push('/plugins/training-core/projects')
    }
  } catch (error) {
    if (authorized()) {
      if (trainingApiErrorStatus(error) === 409) deletePreviewRefresh.value++
      const reason = trainingApiErrorMessage(error, t('training_core.common.errors.unknown', '未知错误'))
      lastDeleteResult.value = { state: 'failed', reason }
      showError(reason)
    }
  } finally { if (current()) deleting.value = false }
}

const projectStreamTarget = computed(() => {
  const id = projectId.value
  if (!id) return null
  const standard = standardUuid(id)
  return {
    ticketUrl: trainingEndpoints.projects.telemetryStreamTicket(id),
    expectedStreamId: `projects/${standard}/telemetry`,
    eventType: 'training.project.updated',
    validateData: (data: Record<string, unknown>) =>
      typeof data.project_id === 'string' && sameUuid(data.project_id, id),
  }
})
function refreshOrMarkPanel(tab: 'datasets' | 'env-presets' | 'members' | 'code') {
  if (activeTab.value === tab) {
    dirtyPanels.delete(tab)
    if (tab === 'datasets') void datasetPanel.value?.refresh()
    else if (tab === 'env-presets') void envPresetPanel.value?.refresh()
    else if (tab === 'members') void membersPanel.value?.refresh()
    else if (tab === 'code') void codePanel.value?.refresh()
  } else if (visitedPanels.value.has(tab) || (tab === 'code' && codeVisited.value)) {
    dirtyPanels.add(tab)
  }
}
useTrainingRealtimeStream<
  'overview' | 'experiments' | 'jobs' | 'datasets' | 'env_presets' | 'code' | 'members' | 'settings' | 'deletion'
>({
  target: projectStreamTarget,
  active: computed(() => Boolean(project.value) && !loadError.value && hasPermission('plugin.training-core.project.read')),
  kinds: ['overview', 'experiments', 'jobs', 'datasets', 'env_presets', 'code', 'members', 'settings', 'deletion'],
  onUpdate: (kind) => {
    if (kind === 'code') {
      void summary.loadCode()
      refreshOrMarkPanel('code')
      return
    }
    if (kind === 'members') {
      void summary.loadMembers()
      refreshOrMarkPanel('members')
      return
    }
    if (kind === 'datasets') refreshOrMarkPanel('datasets')
    if (kind === 'env_presets') refreshOrMarkPanel('env-presets')
    void load(true, true)
  },
  onCatchup: () => {
    void load(true, true)
    refreshOrMarkPanel('code')
    refreshOrMarkPanel('datasets')
    refreshOrMarkPanel('env-presets')
    refreshOrMarkPanel('members')
  },
})

onMounted(() => {
  void load()
})
watch(() => route.path, (n, o) => { if (n !== o) load() })
watch([canReadExperiments, canReadJobs, canReadDatasets], () => { void load() }, { flush: 'sync' })
watch(projectId, () => {
  visitedPanels.value = new Set([activeTab.value])
  writeScope++; experimentIntent = null
  creatingExp.value = false; creatingExpLoading.value = false
  confirmDelete.value = false; deleting.value = false; lastDeleteResult.value = null
  deletingExperimentId.value = ''; experimentDeleteTokens = {}
  expForm.value = defaultExpForm()
}, { flush: 'sync' })
onUnmounted(() => { destroyed = true; writeScope++; projectReadGeneration++; projectReadController?.abort() })
watch(activeTab, (tab) => {
  const accessibleTab = accessibleProjectTab(tab)
  if (accessibleTab !== tab) {
    activeTab.value = accessibleTab
    return
  }
  if (normalizeProjectTab(route.query.tab) !== tab) {
    void router.replace({ query: tab === 'overview' ? {} : { tab } })
  }
})
watch(() => route.query.tab, (tab) => {
  const next = accessibleProjectTab(tab)
  if (activeTab.value !== next) activeTab.value = next
})
watch(() => route.query, query => {
  if (!project.value) return
  const tab = accessibleProjectTab(query.tab)
  if (tab !== 'experiments' && tab !== 'jobs') return
  const options = parseProjectActivityQuery(query, tab), catalog = tab === 'experiments' ? experimentPage : jobPage
  if (options.page !== catalog.page.value || options.pageSize !== catalog.pageSize.value || options.sortBy !== catalog.sortBy.value || options.descending !== catalog.descending.value) {
    void catalog.load(options.page, options.pageSize, options.sortBy, options.descending)
  }
})
watch(() => [loadingProject.value, experimentPage.page.value, experimentPage.loading.value, jobPage.page.value, jobPage.loading.value], () => {
  const tab = accessibleProjectTab(route.query.tab)
  if (!project.value || loadingProject.value || (tab !== 'experiments' && tab !== 'jobs')) return
  const catalog = tab === 'experiments' ? experimentPage : jobPage
  if (catalog.loading.value || catalog.readState.value !== 'available') return
  const options = parseProjectActivityQuery(route.query, tab)
  if (options.page === catalog.requestedPage.value && options.page !== catalog.page.value) void router.replace({ query: { tab, ...projectActivityQuery({ ...options, page: catalog.page.value }, tab) } })
})
watch([project, canReadExperiments, canReadJobs, canReadDatasets, canReadEnvPresets], () => {
  const next = accessibleProjectTab(activeTab.value)
  if (activeTab.value !== next) activeTab.value = next
})
</script>

<style scoped>
.training-project-detail__surface {
  overflow: visible;
  background: transparent;
}

.training-project-detail :deep(.v-btn:not(.v-btn--icon):not(.v-tab):not(.v-btn-group > .v-btn)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-project-detail__tabs {
  --v-tabs-height: 40px;
}

.training-project-detail__tabs :deep(.v-tab) {
  min-width: 0;
  height: 40px;
  min-height: 40px;
  padding-inline: 14px;
  font-size: 13.5px;
  font-weight: 500;
  color: rgba(var(--v-theme-on-surface), 0.72);
  border-bottom: 2px solid transparent;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-project-detail__tabs :deep(.v-tab:not(.v-tab--selected):hover) {
  color: rgba(var(--v-theme-on-surface), 0.94);
  background: rgba(var(--v-theme-on-surface), 0.04);
}

.training-project-detail__tabs :deep(.v-tab--selected) {
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
  border-bottom-color: rgb(var(--v-theme-primary));
}

.training-project-detail__tab-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  margin-left: 6px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

.training-project-detail__tabs :deep(.v-tab--selected) .training-project-detail__tab-count {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.training-project-detail__surface :deep(.v-window) { min-height: 0; }
.training-project-detail__surface :deep(.v-tab--selected .v-btn__overlay) { opacity: 0; }
.training-project-detail__surface :deep(.v-tab:focus:not(:focus-visible)) { outline: none; box-shadow: none; }
.training-project-detail__surface :deep(.v-tab:focus-visible) {
  outline: none;
  box-shadow: inset 0 0 0 1.5px rgba(var(--v-theme-primary), 0.45);
  border-radius: 6px 6px 0 0;
}

.training-project-detail__tab-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.training-project-detail__surface > :deep(.v-divider),
.training-project-detail__overview :deep(.project-overview__design-card > .v-divider) {
  margin: 0;
}

.training-project-detail__overview,
.training-project-detail__panel {
  padding: 16px 0 0;
  min-width: 0;
}

.training-project-detail__surface-panel {
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  box-shadow: var(--sm-shadow, none);
}

.training-project-detail__surface-panel :deep(.v-table) {
  border: 0;
  border-radius: 0;
}

.training-project-detail__threshold {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 20px;
  max-width: 640px;
}

.training-project-detail__threshold :deep(.v-input) {
  flex: 1 1 320px;
  min-width: 0;
}

.training-project-detail__tab-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  min-height: 50px;
  padding: 10px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.training-project-detail__catalog,
.training-project-detail__catalog-data { min-inline-size: 0; }
.training-project-detail__catalog-header {
  padding: 0 0 12px;
  border-bottom: 0;
  background: transparent;
}
.training-project-detail__tab-actions { flex-wrap: wrap; }

.training-project-detail__tab-title {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.training-project-detail__tab-title h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14.5px;
  font-weight: 650;
  line-height: 1.3;
}

.training-project-detail__count-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: rgba(var(--v-theme-surface-variant), 0.85);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
</style>
