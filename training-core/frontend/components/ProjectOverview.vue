<template>
  <div
    class="project-overview"
    :aria-label="t('training_core.projectDetail.overview.ariaLabel', '项目概览')"
  >
    <section
      class="project-overview__stats-section"
      :aria-label="t('training_core.projectDetail.overview.statsAria', '项目概览统计')"
      :aria-busy="props.loading"
    >
      <div class="project-overview__stats-grid">
        <article
          v-for="stat in statisticCards"
          :key="stat.key"
          class="project-overview__stat-card"
          :class="[
            `project-overview__stat-card--${stat.tone}`,
            { 'project-overview__stat-card--interactive': Boolean(stat.targetTab) && !props.loading },
          ]"
          @click="stat.targetTab && !props.loading && emit('openTab', stat.targetTab)"
        >
          <div class="project-overview__stat-head">
            <span class="project-overview__stat-label project-overview__stat-label--desktop">{{ stat.label }}</span>
            <span class="project-overview__stat-label project-overview__stat-label--mobile">{{ stat.mobileLabel }}</span>
            <span class="project-overview__stat-icon" aria-hidden="true">
              <v-icon :icon="stat.icon" size="18" />
            </span>
          </div>
          <div class="project-overview__stat-copy">
            <strong v-if="!props.loading" class="project-overview__stat-value project-overview__stat-value--desktop">{{ stat.value }}</strong>
            <strong v-if="!props.loading" class="project-overview__stat-value project-overview__stat-value--mobile">{{ stat.mobileValue }}</strong>
            <span v-else class="project-overview__stat-skeleton" aria-hidden="true" />
            <small v-if="!props.loading" class="project-overview__stat-note--desktop" :title="stat.note">{{ stat.note }}</small>
            <small v-if="!props.loading" class="project-overview__stat-note--mobile" :title="stat.mobileNote">{{ stat.mobileNote }}</small>
          </div>
        </article>
      </div>
    </section>

    <section v-if="props.projectQuota" class="project-overview__quota" :aria-label="t('training_core.projectPool.metrics.ariaLabel', '资源池用量')">
      <header><h2>{{ t('training_core.projectPool.projectQuotaTitle', '项目额度（GPU·小时）') }}</h2></header>
      <dl>
        <div class="project-overview__quota-remaining"><dt>{{ t('training_core.projectPool.metrics.remainingExplicit', '剩余额度') }}</dt><dd>{{ quotaText(props.projectQuota.remaining) }}</dd></div>
        <div><dt>{{ t('training_core.projectPool.metrics.total', '总额度') }}</dt><dd>{{ quotaText(props.projectQuota.total) }}</dd></div>
        <div><dt>{{ t('training_core.projectPool.metrics.used', '已使用') }}</dt><dd>{{ quotaText(props.projectQuota.used) }}</dd></div>
        <div><dt>{{ t('training_core.projectPool.metrics.reserved', '预留中') }}</dt><dd>{{ quotaText(props.projectQuota.reserved) }}</dd></div>
      </dl>
    </section>

    <v-alert
      v-if="!props.defaultResourcePool"
      class="project-overview__resource-warning"
      type="warning"
      variant="tonal"
      border="start"
      density="compact"
    >
      <template #prepend>
        <v-icon icon="mdi-alert-outline" size="18" aria-hidden="true" />
      </template>
      <div class="project-overview__warning-copy">
        <strong>{{ t('training_core.projectDetail.overview.resourcePoolWarning.title', '未配置默认资源池') }}</strong>
        <span>{{ t('training_core.projectDetail.overview.resourcePoolWarning.description', '当前项目未配置默认资源池，提交训练任务时需要手动选择资源。') }}</span>
      </div>
      <template #append>
        <v-btn
          v-if="props.canManageProject"
          variant="outlined"
          color="warning"
          size="small"
          rounded="lg"
          @click="emit('openTab', 'settings')"
        >
          {{ t('training_core.projectDetail.overview.resourcePoolWarning.configure', '配置资源池') }}
        </v-btn>
      </template>
    </v-alert>

    <section
      class="project-overview__design-cards"
      :aria-label="t('training_core.projectDetail.overview.cardsAria', '项目最新信息')"
    >
      <v-card
        class="project-overview__design-card project-overview__design-card--experiment"
        :class="{ 'project-overview__design-card--empty': !latestExperimentRow }"
        elevation="0"
      >
        <v-card-title class="project-overview__design-card-heading">
          <div class="project-overview__design-card-title">
            <span class="project-overview__design-card-icon project-overview__design-card-icon--experiment" aria-hidden="true">
              <v-icon icon="mdi-flask-outline" size="20" />
            </span>
            <h2>{{ t('training_core.projectDetail.overview.latestExperiment.title', '最新实验') }}</h2>
          </div>
          <ProjectOverviewActivityActions kind="experiment" :loading="props.loading" :read-state="props.experimentReadState"
            @all="emit('openTab', 'experiments')" />
        </v-card-title>
        <v-divider />
        <v-card-text v-if="props.loading" class="project-overview__design-card-loading" aria-live="polite">
          <v-skeleton-loader type="list-item-three-line" />
        </v-card-text>
        <v-card-text v-else-if="!latestExperimentRow" class="project-overview__design-card-empty">
          <StateIllustration :name="props.experimentReadState === 'forbidden' ? 'no-permission' : props.experimentReadState === 'error' ? 'error' : 'no-experiments'" :width="100" />
          <span>{{ experimentEmptyMessage }}</span>
          <v-btn v-if="props.experimentReadState === 'available' && props.canCreateExperiment" variant="tonal" color="primary" size="small" rounded="lg" prepend-icon="mdi-plus" class="mt-1" @click="!props.loading && emit('createExperiment')">
            {{ t('training_core.projectDetail.experiments.actions.create', '新建实验') }}
          </v-btn>
        </v-card-text>
        <v-card-text v-else class="project-overview__design-card-body">
          <div class="project-overview__design-card-name-row">
            <button
              class="project-overview__design-card-name"
              type="button"
              :title="latestExperimentRow.experiment.name"
              @click="openLatestExperiment"
            >
              {{ latestExperimentRow.experiment.name }}
            </button>
            <v-chip
              v-if="latestExperimentRow.job"
              size="small"
              variant="tonal"
              :color="stateColor(latestExperimentRow.job.state)"
            >
              <v-icon start :icon="stateIcon(latestExperimentRow.job.state)" size="14" />
              {{ stateLabel(latestExperimentRow.job.state) }}
            </v-chip>
          </div>
          <dl class="project-overview__design-facts">
            <div>
              <dt>{{ t('training_core.projectDetail.overview.latestExperiment.fields.creator', '创建者') }}</dt>
              <dd>{{ identityLabel(latestExperimentRow.experiment.created_by, latestExperimentRow.experiment.created_by_id) }}</dd>
            </div>
            <div>
              <dt>{{ t('training_core.projectDetail.overview.latestExperiment.fields.createdAt', '创建时间') }}</dt>
              <dd class="project-overview__design-mono">{{ formatTime(latestExperimentRow.experiment.created_at) }}</dd>
            </div>
            <div>
              <dt>{{ t('training_core.projectDetail.overview.latestExperiment.fields.description', '实验说明') }}</dt>
              <dd :title="experimentDescription(latestExperimentRow.experiment)">
                {{ experimentDescription(latestExperimentRow.experiment) }}
              </dd>
            </div>
            <div v-if="experimentDatasetItems.length" data-test="overview-dataset">
              <dt>{{ t('training_core.projectDetail.overview.latestExperiment.fields.dataset', '数据集') }}</dt>
              <dd class="project-overview__dataset-list">
                <template v-for="item in experimentDatasetItems" :key="item.versionId">
                  <RouterLink v-if="item.to" :to="item.to" class="project-overview__dataset-link" :title="item.label">
                    {{ item.label }}
                  </RouterLink>
                  <span v-else :title="item.label">{{ item.label }}</span>
                </template>
              </dd>
            </div>
          </dl>
        </v-card-text>
      </v-card>

      <v-card
        class="project-overview__design-card project-overview__design-card--job"
        :class="{ 'project-overview__design-card--empty': !latestJob }"
        elevation="0"
      >
        <v-card-title class="project-overview__design-card-heading">
          <div class="project-overview__design-card-title">
            <span class="project-overview__design-card-icon project-overview__design-card-icon--job" aria-hidden="true">
              <v-icon icon="mdi-play-circle-outline" size="20" />
            </span>
            <h2>{{ t('training_core.projectDetail.overview.latestJob.title', '最新训练任务') }}</h2>
          </div>
          <ProjectOverviewActivityActions kind="job" :loading="props.loading" :read-state="props.jobReadState"
            @all="emit('openTab', 'jobs')" />
        </v-card-title>
        <v-divider />
        <v-card-text v-if="props.loading" class="project-overview__design-card-loading" aria-live="polite">
          <v-skeleton-loader type="list-item-three-line" />
        </v-card-text>
        <v-card-text v-else-if="!latestJob" class="project-overview__design-card-empty">
          <StateIllustration :name="props.jobReadState === 'forbidden' ? 'no-permission' : props.jobReadState === 'error' ? 'error' : 'no-training-jobs'" :width="100" />
          <span>{{ jobEmptyMessage }}</span>
        </v-card-text>
        <v-card-text v-else class="project-overview__design-card-body">
          <div class="project-overview__design-card-name-row">
            <button
              class="project-overview__design-card-name"
              type="button"
              :title="jobDisplayName(latestJob)"
              @click="openLatestJob"
            >
              {{ jobDisplayName(latestJob) }}
            </button>
            <v-chip size="small" variant="tonal" :color="stateColor(latestJob.state)">
              <v-icon start :icon="stateIcon(latestJob.state)" size="14" />
              {{ stateLabel(latestJob.state) }}
            </v-chip>
          </div>
          <dl class="project-overview__design-facts">
            <div>
              <dt>{{ t('training_core.projectDetail.overview.latestJob.fields.experiment', '实验') }}</dt>
              <dd>{{ latestJobExperimentName }}</dd>
            </div>
            <div>
              <dt>{{ t('training_core.projectDetail.overview.latestJob.fields.startedAt', '开始时间') }}</dt>
              <dd class="project-overview__design-mono">{{ formatTime(latestJob.started_at || latestJob.submitted_at || latestJob.created_at) }}</dd>
            </div>
            <div v-if="jobDatasetItems.length" data-test="overview-dataset">
              <dt>{{ t('training_core.projectDetail.overview.latestJob.fields.dataset', '数据集') }}</dt>
              <dd class="project-overview__dataset-list">
                <template v-for="item in jobDatasetItems" :key="item.versionId">
                  <RouterLink v-if="item.to" :to="item.to" class="project-overview__dataset-link" :title="item.label">
                    {{ item.label }}
                  </RouterLink>
                  <span v-else :title="item.label">{{ item.label }}</span>
                </template>
              </dd>
            </div>
            <div>
              <dt>{{ t('training_core.projectDetail.overview.latestJob.fields.updatedAt', '最近更新') }}</dt>
              <dd class="project-overview__design-mono">{{ formatTime(latestJob.updated_at || latestJob.finished_at || latestJob.created_at) }}</dd>
            </div>
          </dl>
        </v-card-text>
      </v-card>

      <v-card
        class="project-overview__design-card project-overview__design-card--code"
        :class="{ 'project-overview__design-card--empty': !repositoryLabel }"
        elevation="0"
      >
        <v-card-title class="project-overview__design-card-heading">
          <div class="project-overview__design-card-title">
            <span class="project-overview__design-card-icon project-overview__design-card-icon--code" aria-hidden="true">
              <v-icon icon="mdi-source-repository" size="20" />
            </span>
            <h2>{{ t('training_core.projectDetail.overview.code.title', '代码与仓库') }}</h2>
          </div>
        </v-card-title>
        <v-divider />
        <v-card-text v-if="props.loading || props.codeLoading" class="project-overview__design-card-loading" aria-live="polite">
          <v-skeleton-loader type="list-item-three-line" />
        </v-card-text>
        <v-card-text v-else-if="props.codeReadState !== 'available'" class="project-overview__design-card-body">
          <TrainingLoadState
            compact
            :tone="props.codeReadState === 'forbidden' ? 'forbidden' : 'error'"
            :title="t(`training_core.projectDetail.overview.code.${props.codeReadState === 'forbidden' ? 'noPermission' : 'loadFailed'}`)"
            :show-retry="props.codeReadState === 'error'"
            @retry="emit('retryCode')"
          />
        </v-card-text>
        <v-card-text v-else-if="!repositoryLabel" class="project-overview__design-card-empty project-overview__design-card-empty--code">
          <StateIllustration name="no-repository" :width="100" />
          <span class="project-overview__design-card-empty-title">{{ t('training_core.projectDetail.overview.code.empty', '尚未创建代码仓库') }}</span>
          <p class="project-overview__design-code-hint">
            {{ t('training_core.projectDetail.overview.code.hint', '代码仓库随项目自动开通。') }}
          </p>
          <v-btn v-if="props.canOpenCode" variant="tonal" color="primary" size="small" rounded="lg" append-icon="mdi-chevron-right" class="mt-1"
            :aria-label="t('training_core.projectDetail.overview.code.openAria', '打开代码管理')" @click="!props.loading && emit('openCode')">
            {{ t('training_core.projectDetail.overview.code.openAria', '打开代码管理') }}
          </v-btn>
        </v-card-text>
        <v-card-text v-else class="project-overview__design-card-body">
          <dl class="project-overview__design-facts">
            <div>
              <dt>{{ t('training_core.projectDetail.overview.code.fields.repository', '仓库地址') }}</dt>
              <dd>
                <button
                  v-if="repositoryLabel"
                  class="project-overview__design-fact-link"
                  type="button"
                  :title="repositoryLabel"
                  @click="emit('openCode')"
                >
                  {{ repositoryLabel }}
                  <v-icon icon="mdi-chevron-right" size="14" aria-hidden="true" />
                </button>
                <span v-else class="project-overview__design-muted">
                  {{ t('training_core.projectDetail.overview.code.noRepository', '尚未创建代码仓库') }}
                </span>
              </dd>
            </div>
            <div>
              <dt>{{ t('training_core.projectDetail.overview.code.fields.defaultBranch', '默认分支') }}</dt>
              <dd>
                <span class="project-overview__design-branch">{{ repositoryDefaultBranch }}</span>
              </dd>
            </div>
          </dl>
        </v-card-text>
      </v-card>
    </section>

    <v-progress-linear v-if="!props.loading && props.memberLoading" indeterminate :aria-label="t('training_core.common.loading')" />
    <TrainingLoadState
      v-else-if="!props.loading && props.memberReadState !== 'available'"
      surface
      compact
      :tone="props.memberReadState === 'forbidden' ? 'forbidden' : 'error'"
      :title="t(`training_core.projectDetail.overview.members.${props.memberReadState === 'forbidden' ? 'noPermission' : 'loadFailed'}`)"
      :show-retry="props.memberReadState === 'error'"
      @retry="emit('retryMembers')"
    />
  </div>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed } from 'vue'
import { RouterLink } from 'vue-router'
import type { JobDatasetVersionReference } from '../types/experimentDetail.ts'
import { canonicalUuid, sameUuid } from '../utils/uuid.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import ProjectOverviewActivityActions from './ProjectOverviewActivityActions.vue'
import TrainingLoadState from './TrainingLoadState.vue'

interface ProjectOverviewIdentity {
  username?: string
  userName?: string
  real_name?: string
  realName?: string
  display_name?: string
  displayName?: string
}

interface ProjectOverviewExperiment {
  id: string
  name: string
  description?: string | null
  created_by_id?: number | string | null
  created_by?: ProjectOverviewIdentity | null
  created_at?: string | null
  updated_at?: string | null
}

interface ProjectOverviewJob {
  id: string
  project_id?: string | null
  name?: string | null
  entrypoint?: string | null
  experiment_id?: string | null
  experiment_name?: string | null
  state?: string | null
  dataset_version_ids?: string[]
  dataset_version_labels?: Array<string | null>
  dataset_version_refs?: JobDatasetVersionReference[]
  env_preset_version_label?: string | null
  created_at?: string | null
  updated_at?: string | null
  submitted_at?: string | null
  started_at?: string | null
  finished_at?: string | null
}

interface ProjectOverviewRepository {
  id: string
  url?: string | null
  default_branch?: string | null
  status?: string | null
}


type OverviewReadState = 'available' | 'forbidden' | 'error'

interface StatCard {
  key: string
  icon: string
  tone: 'primary' | 'success' | 'info' | 'warning'
  targetTab?: string
  value: string
  label: string
  note: string
  mobileValue: string
  mobileLabel: string
  mobileNote: string
}

interface ExperimentRow {
  experiment: ProjectOverviewExperiment
  job: ProjectOverviewJob | null
}


const props = withDefaults(defineProps<{
  projectId?: string
  canReadDatasets?: boolean
  experiments: ProjectOverviewExperiment[]
  experimentTotal: number
  experimentReadState?: OverviewReadState
  jobs: ProjectOverviewJob[]
  repositories: ProjectOverviewRepository[]
  jobTotal?: number | null
  jobReadState?: OverviewReadState
  datasetVersionCount?: number | null
  datasetReadState?: OverviewReadState
  memberCount?: number | null
  codeReadState?: OverviewReadState
  codeLoading?: boolean
  memberReadState?: OverviewReadState
  memberLoading?: boolean
  projectQuota?: { total: string; used: string | null; reserved: string | null; remaining: string } | null
  defaultResourcePool: { slug: string; name: string } | null
  canOpenCode: boolean
  canManageProject: boolean
  canCreateExperiment?: boolean
  loading?: boolean
}>(), {
  projectId: '',
  canReadDatasets: false,
  experimentReadState: 'available',
  jobTotal: null,
  jobReadState: 'forbidden',
  datasetVersionCount: null,
  datasetReadState: 'forbidden',
  memberCount: null,
  codeReadState: 'available',
  codeLoading: false,
  memberReadState: 'available',
  memberLoading: false,
  canCreateExperiment: false,
  loading: false,
})

const emit = defineEmits<{
  openExperiment: [id: string]
  openJob: [id: string]
  openCode: []
  createExperiment: []
  openTab: [tab: string]
  retryCode: []
  retryMembers: []
}>()

const { t } = useTrainingI18n()
function quotaText(value: string | null) { if (value === null || value === '') return '—'; return /^-?\d+\.\d+$/.test(value) ? value.replace(/0+$/, '').replace(/\.$/, '') : value }

function openLatestExperiment(): void {
  if (!props.loading && props.experimentReadState === 'available' && latestExperimentRow.value) emit('openExperiment', latestExperimentRow.value.experiment.id)
}
function openLatestJob(): void {
  if (!props.loading && props.jobReadState === 'available' && latestJob.value) emit('openJob', latestJob.value.id)
}

const experimentStateCounts = computed<{ running: number; completed: number } | null>(() => {
  if (props.experimentReadState !== 'available') return null
  if (props.jobReadState !== 'available') return null
  if (props.jobTotal === null || props.jobTotal !== props.jobs.length) return null

  let running = 0
  let completed = 0
  const experimentIds = new Set(props.jobs.map(job => job.experiment_id).filter((id): id is string => Boolean(id)))
  for (const experimentId of experimentIds) {
    const state = latestJobFor(experimentId)?.state
    if (state && ['queued', 'pending_approval', 'allocating', 'scheduled', 'dispatching', 'running'].includes(state)) {
      running += 1
    } else if (state === 'completed') {
      completed += 1
    }
  }
  return { running, completed }
})

const experimentEmptyMessage = computed(() => {
  if (props.experimentReadState === 'forbidden') {
    return t('training_core.projectDetail.overview.latestExperiment.noPermission', '暂无实验读取权限')
  }
  if (props.experimentReadState === 'error') {
    return t('training_core.projectDetail.overview.latestExperiment.loadFailed', '暂时无法加载实验，请刷新或稍后重试。')
  }
  return t('training_core.projectDetail.overview.latestExperiment.empty', '暂无实验')
})

const experimentStatsNote = computed(() => {
  if (props.experimentReadState === 'forbidden') {
    return t('training_core.projectDetail.overview.stats.experiments.noPermission', '暂无读取权限')
  }
  if (props.experimentReadState === 'error') {
    return t('training_core.projectDetail.overview.stats.experiments.loadFailed', '加载失败')
  }
  return t('training_core.projectDetail.overview.stats.experiments.note', '项目中的实验数量')
})

const jobStatsNote = computed(() => {
  if (props.jobReadState === 'forbidden') {
    return t('training_core.projectDetail.overview.stats.jobs.noPermission', '暂无读取权限')
  }
  if (props.jobReadState === 'error') {
    return t('training_core.projectDetail.overview.stats.jobs.loadFailed', '加载失败')
  }
  if (!experimentStateCounts.value) {
    return t('training_core.projectDetail.overview.stats.jobs.incomplete', '任务数据不完整')
  }
  return t('training_core.projectDetail.overview.stats.jobs.source', '按最新任务状态统计')
})

const jobMobileValue = computed(() => (
  props.jobReadState === 'available' ? displayStat(props.jobTotal) : displayStat(null)
))

const jobMobileNote = computed(() => {
  if (props.jobReadState === 'forbidden') return t('training_core.projectDetail.overview.stats.jobs.noPermission', '暂无读取权限')
  if (props.jobReadState === 'error') return t('training_core.projectDetail.overview.stats.jobs.loadFailed', '加载失败')
  return t('training_core.projectDetail.overview.stats.mobile.total', '总计')
})

const datasetStatsNote = computed(() => {
  if (props.datasetReadState === 'forbidden') {
    return t('training_core.projectDetail.overview.stats.datasets.noPermission', '暂无读取权限')
  }
  if (props.datasetReadState === 'error') {
    return t('training_core.projectDetail.overview.stats.datasets.loadFailed', '加载失败')
  }
  return t('training_core.projectDetail.overview.stats.datasets.note', '项目中的数据集版本总数')
})

const statisticCards = computed<StatCard[]>(() => [
  {
    key: 'experiments',
    icon: 'mdi-flask-outline',
    tone: 'primary',
    targetTab: props.experimentReadState === 'available' ? 'experiments' : undefined,
    value: props.experimentReadState === 'available' ? displayStat(props.experimentTotal) : displayStat(null),
    label: t('training_core.projectDetail.overview.stats.experiments.label', '实验总数'),
    note: experimentStatsNote.value,
    mobileValue: props.experimentReadState === 'available' ? displayStat(props.experimentTotal) : displayStat(null),
    mobileLabel: t('training_core.projectDetail.overview.stats.mobile.experiments', '实验数'),
    mobileNote: props.experimentReadState === 'available'
      ? t('training_core.projectDetail.overview.stats.mobile.total', '总计')
      : experimentStatsNote.value,
  },
  {
    key: 'running-experiments',
    icon: 'mdi-play-circle-outline',
    tone: 'success',
    targetTab: props.jobReadState === 'available' ? 'jobs' : undefined,
    value: displayStat(experimentStateCounts.value?.running ?? null),
    label: t('training_core.projectDetail.overview.stats.runningExperiments.label', '进行中实验'),
    note: jobStatsNote.value,
    mobileValue: jobMobileValue.value,
    mobileLabel: t('training_core.projectDetail.overview.stats.mobile.jobs', '训练任务'),
    mobileNote: jobMobileNote.value,
  },
  {
    key: 'completed-experiments',
    icon: 'mdi-check-circle-outline',
    tone: 'info',
    targetTab: props.experimentReadState === 'available' ? 'experiments' : undefined,
    value: displayStat(experimentStateCounts.value?.completed ?? null),
    label: t('training_core.projectDetail.overview.stats.completedExperiments.label', '已完成实验'),
    note: jobStatsNote.value,
    mobileValue: displayStat(props.datasetReadState === 'available' ? props.datasetVersionCount : null),
    mobileLabel: t('training_core.projectDetail.overview.stats.mobile.datasets', '数据集版本'),
    mobileNote: props.datasetReadState === 'available'
      ? t('training_core.projectDetail.overview.stats.mobile.total', '总计')
      : datasetStatsNote.value,
  },
  {
    key: 'dataset-versions',
    icon: 'mdi-database-outline',
    tone: 'warning',
    targetTab: props.datasetReadState === 'available' ? 'datasets' : undefined,
    value: props.datasetReadState === 'available' ? displayStat(props.datasetVersionCount) : displayStat(null),
    label: t('training_core.projectDetail.overview.stats.datasets.label', '数据集版本'),
    note: datasetStatsNote.value,
    mobileValue: displayStat(props.memberReadState === 'available' ? props.memberCount : null),
    mobileLabel: t('training_core.projectDetail.overview.stats.mobile.members', '成员'),
    mobileNote: props.memberLoading ? t('training_core.common.loading') : props.memberReadState === 'available' ? t('training_core.projectDetail.overview.stats.mobile.total', '总计') : t(`training_core.projectDetail.overview.members.${props.memberReadState === 'forbidden' ? 'noPermission' : 'loadFailed'}`),
  },
])

/** 概览卡片展示的仓库：优先当前 active 仓库，回退到任意仓库。 */
const overviewRepository = computed(() => {
  if (props.codeReadState !== 'available') return null
  return props.repositories.find(item => item.status === 'active') || props.repositories[0] || null
})

/** 仓库仍在创建中；概览据此显示「创建中」而不是「暂无提交」。 */
const overviewProvisioning = computed(() =>
  props.codeReadState === 'available' && props.repositories.some(item => item.status === 'provisioning')
  && !props.repositories.some(item => item.status === 'active'))

const repositoryLabel = computed(() =>
  overviewRepository.value ? repositoryName(overviewRepository.value.url) : '',
)

const repositoryDefaultBranch = computed(() =>
  overviewRepository.value?.default_branch || t('training_core.common.empty', '—'),
)

const experimentRows = computed<ExperimentRow[]>(() => {
  const rows = [...props.experiments]
    .sort((left, right) => timestamp(right.created_at) - timestamp(left.created_at))
  return rows.map(experiment => ({
    experiment,
    job: latestJobFor(experiment.id),
  }))
})

const latestExperimentRow = computed(() => props.experimentReadState === 'available' ? experimentRows.value[0] || null : null)

const latestJob = computed<ProjectOverviewJob | null>(() => (
  props.jobReadState === 'available' ? [...props.jobs].sort((left, right) => timestamp(right.submitted_at || right.created_at) - timestamp(left.submitted_at || left.created_at))[0] || null : null
))

const latestJobExperimentName = computed(() => {
  const latest = latestJob.value
  if (!latest) return t('training_core.common.empty', '—')
  const label = latest.experiment_name?.trim()
  if (label) return label
  const experimentId = latest.experiment_id
  if (!experimentId) return t('training_core.common.empty', '—')
  return props.experiments.find(item => item.id === experimentId)?.name
    || t('training_core.common.empty', '—')
})

const jobEmptyMessage = computed(() => {
  if (props.jobReadState === 'error') {
    return t('training_core.projectDetail.overview.latestJob.loadFailed', '暂时无法加载训练任务，请刷新或稍后重试。')
  }
  if (props.jobReadState === 'forbidden') {
    return t('training_core.projectDetail.overview.latestJob.noPermission', '暂无训练任务读取权限')
  }
  return t('training_core.projectDetail.overview.latestJob.empty', '暂无训练任务')
})

function latestJobFor(experimentId: string): ProjectOverviewJob | null {
  return [...props.jobs]
    .filter(job => job.experiment_id === experimentId)
    .sort((left, right) => jobTimestamp(right) - jobTimestamp(left))[0] || null
}

function jobTimestamp(job: ProjectOverviewJob): number {
  return timestamp(job.finished_at || job.started_at || job.updated_at || job.submitted_at || job.created_at)
}

function jobDisplayName(job: ProjectOverviewJob): string {
  const name = job.name?.trim() || job.entrypoint?.trim()
  return name || t('training_core.projectDetail.overview.latestJob.fallbackName', '未命名训练任务')
}

function experimentDescription(experiment: ProjectOverviewExperiment): string {
  return experiment.description?.trim()
    || t('training_core.projectDetail.overview.latestExperiment.noDescription', '未填写实验说明')
}

function identityLabel(identity: ProjectOverviewIdentity | null | undefined, id: number | string | null | undefined): string {
  const label = identity?.display_name
    || identity?.displayName
    || identity?.real_name
    || identity?.realName
    || identity?.username
    || identity?.userName
  if (label?.trim()) return label.trim()
  return id === null || id === undefined
    ? t('training_core.common.empty', '—')
    : t('training_core.projectDetail.overview.identity.unknown', '未知用户')
}

function displayStat(value: number | null | undefined): string {
  return value === null || value === undefined ? t('training_core.common.empty', '—') : String(value)
}

const isUuid = (value: string): boolean => /^(?:[a-f\d]{32}|[a-f\d]{8}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{4}-[a-f\d]{12})$/i.test(value)
function datasetItems(job: ProjectOverviewJob | null | undefined) {
  if (!job || (job.project_id && props.projectId && !sameUuid(job.project_id, props.projectId))) return []
  const refs = new Map((job.dataset_version_refs || []).map(ref => [canonicalUuid(ref.version_id), ref]))
  const seen = new Set<string>()
  return (job.dataset_version_ids || []).flatMap((versionId, index) => {
    if (!isUuid(versionId)) return []
    const key = canonicalUuid(versionId)
    if (seen.has(key)) return []
    seen.add(key)
    const ref = refs.get(key)
    const label = ref?.label?.trim() || job.dataset_version_labels?.[index]?.trim()
    if (!label) return []
    const to = props.canReadDatasets && props.projectId && job.project_id && sameUuid(job.project_id, props.projectId)
      && ref && !ref.archived && isUuid(ref.dataset_id)
      ? {
          path: `/plugins/training-core/datasets/${encodeURIComponent(ref.dataset_id)}`,
          query: { projectId: props.projectId, tab: 'versions', versionId },
        }
      : undefined
    return [{ versionId, label, to }]
  })
}
const experimentDatasetItems = computed(() => datasetItems(latestExperimentRow.value?.job))
const jobDatasetItems = computed(() => datasetItems(latestJob.value))


function repositoryName(url: string | null | undefined): string {
  const raw = String(url || '').trim()
  if (!raw) return ''
  try {
    const parsed = new URL(raw)
    const segment = parsed.pathname.split('/').filter(Boolean).pop() || ''
    return segment.replace(/\.git$/i, '')
  } catch {
    const segment = raw.split('/').filter(Boolean).pop() || ''
    return segment.replace(/\.git$/i, '')
  }
}

function stateLabel(state: string | null | undefined): string {
  const labels: Record<string, { key: string; fallback: string }> = {
    queued: { key: 'queued', fallback: '排队中' },
    pending_approval: { key: 'pendingApproval', fallback: '等待审批' },
    allocating: { key: 'allocating', fallback: '分配资源中' },
    scheduled: { key: 'scheduled', fallback: '已调度' },
    dispatching: { key: 'dispatching', fallback: '派发中' },
    running: { key: 'running', fallback: '运行中' },
    completed: { key: 'completed', fallback: '已完成' },
    failed: { key: 'failed', fallback: '失败' },
    cancelled: { key: 'cancelled', fallback: '已取消' },
    preempted: { key: 'preempted', fallback: '被抢占' },
    deleted: { key: 'deleted', fallback: '已删除' },
  }
  const entry = labels[String(state || '')]
  return entry ? t(`training_core.jobStates.${entry.key}`, entry.fallback) : t('training_core.jobStates.unknown', '未知状态')
}

function stateColor(state: string | null | undefined): string {
  if (state === 'completed') return 'success'
  if (state === 'failed') return 'error'
  if (state === 'cancelled' || state === 'preempted') return 'warning'
  if (state === 'running') return 'primary'
  return 'info'
}

function stateIcon(state: string | null | undefined): string {
  if (state === 'completed') return 'mdi-check-circle'
  if (state === 'failed') return 'mdi-alert-circle'
  if (state === 'cancelled' || state === 'preempted') return 'mdi-stop-circle-outline'
  if (state === 'running') return 'mdi-play-circle-outline'
  return 'mdi-clock-outline'
}

function timestamp(value: string | null | undefined): number {
  return value ? Date.parse(value) || 0 : 0
}


function formatTime(value: string | null | undefined): string {
  if (!value) return t('training_core.common.empty', '—')
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime())
    ? value
    : parsed.toLocaleString(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function relativeTime(value: string | null | undefined): string {
  const parsed = timestamp(value)
  if (!parsed) return t('training_core.common.empty', '—')
  const seconds = Math.max(0, Math.round((Date.now() - parsed) / 1000))
  if (seconds < 60) return t('training_core.projectDetail.overview.relative.justNow', '刚刚')
  if (seconds < 3600) return t('training_core.projectDetail.overview.relative.minutes', '{value} 分钟前', { value: Math.max(1, Math.floor(seconds / 60)) })
  if (seconds < 86400) return t('training_core.projectDetail.overview.relative.hours', '{value} 小时前', { value: Math.floor(seconds / 3600) })
  if (seconds < 86400 * 7) return t('training_core.projectDetail.overview.relative.days', '{value} 天前', { value: Math.floor(seconds / 86400) })
  return new Date(parsed).toLocaleString(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}
</script>

<style scoped>
.project-overview__quota { border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .14)); border-radius: 12px; padding: 16px; background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface)); }
.project-overview__quota h2 { font-size: 15px; font-weight: 650; margin: 0 0 12px; }
.project-overview__quota dl { margin: 0; display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap: 12px; }
.project-overview__quota dl > div { min-width: 0; padding: 8px 12px; border-radius: 8px; background: rgba(var(--v-theme-on-surface), .035); }
.project-overview__quota dt { font-size: 12px; color: rgba(var(--v-theme-on-surface), .68); }
.project-overview__quota dd { margin: 4px 0 0; font-size: 20px; font-weight: 650; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.project-overview__quota .project-overview__quota-remaining { background: rgba(var(--v-theme-primary), .09); }
.project-overview__quota-remaining dd { color: rgb(var(--v-theme-primary)); }
@media (max-width: 640px) { .project-overview__quota dl { grid-template-columns: repeat(2,minmax(0,1fr)); } }
.project-overview {
  container: project-overview / inline-size;
  display: grid;
  gap: 16px;
  min-width: 0;
}

.project-overview__stats-section {
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
}

.project-overview__stats-heading {
  display: flex;
  align-items: center;
  min-height: 24px;
}

.project-overview__stats-heading h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 16px;
  font-weight: 680;
  line-height: 1.35;
}

.project-overview__stats-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.project-overview__stat-card {
  display: grid;
  gap: 6px;
  min-width: 0;
  padding: 14px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-overview__stat-card--interactive {
  cursor: pointer;
}

.project-overview__stat-card--interactive:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
}

.project-overview__stat-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}

.project-overview__stat-icon {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 6px;
}

.project-overview__stat-card--primary .project-overview__stat-icon {
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.1);
}

.project-overview__stat-card--success .project-overview__stat-icon {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.1);
}

.project-overview__stat-card--info .project-overview__stat-icon {
  color: rgb(var(--v-theme-info));
  background: rgba(var(--v-theme-info), 0.1);
}

.project-overview__stat-card--warning .project-overview__stat-icon {
  color: rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), 0.12);
}

.project-overview__stat-copy {
  display: grid;
  min-width: 0;
  align-content: start;
  gap: 4px;
}

.project-overview__stat-value {
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  font-size: 24px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.15;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-overview__stat-label {
  overflow: hidden;
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.3;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-overview__stat-copy small {
  overflow: hidden;
  color: rgba(var(--v-theme-on-surface), 0.52);
  font-size: 11.5px;
  line-height: 1.35;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-overview__stat-skeleton {
  display: block;
  width: 60px;
  height: 26px;
  border-radius: 5px;
  background: rgba(var(--v-theme-on-surface), 0.12);
}

.project-overview__stat-value--mobile,
.project-overview__stat-label--mobile,
.project-overview__stat-note--mobile {
  display: none;
}

.project-overview__design-cards {
  display: grid;
  align-items: stretch;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  min-width: 0;
  gap: 14px;
}

.project-overview__design-card {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.project-overview__design-card--empty {
  min-height: 0;
}

.project-overview__design-card-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-width: 0;
  min-height: 50px;
  padding: 6px 14px;
  gap: 10px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 34%, rgb(var(--v-theme-surface)));
}

.project-overview__design-card-title {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 9px;
}

.project-overview__design-card-title h2 {
  overflow: hidden;
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-overview__design-card-icon {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
}

.project-overview__design-card-icon--experiment {
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.1);
}

.project-overview__design-card-icon--job {
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.1);
}

.project-overview__design-card-icon--code {
  color: rgb(var(--v-theme-info));
  background: rgba(var(--v-theme-info), 0.1);
}

.project-overview__design-card-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  padding: 16px;
}

.project-overview__design-card-name-row {
  display: flex;
  align-items: center;
  min-width: 0;
  flex-wrap: wrap;
  gap: 8px;
}

.project-overview__design-card-name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  padding: 0;
  border: 0;
  color: rgb(var(--v-theme-on-surface));
  background: transparent;
  cursor: pointer;
  font: inherit;
  font-size: 16px;
  font-weight: 680;
  line-height: 1.4;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-overview__design-card-name:hover,
.project-overview__design-fact-link:hover {
  color: rgb(var(--v-theme-primary));
  text-decoration: underline;
}

.project-overview__design-facts {
  display: grid;
  min-width: 0;
  margin: 12px 0 0;
  gap: 8px;
}

.project-overview__design-facts > div {
  display: grid;
  grid-template-columns: minmax(72px, 0.75fr) minmax(0, 1.25fr);
  align-items: start;
  min-width: 0;
  gap: 10px;
}

.project-overview__design-facts dt {
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 12px;
  line-height: 1.5;
}

.project-overview__design-facts dd {
  min-width: 0;
  margin: 0;
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  line-height: 1.5;
  overflow-wrap: anywhere;
  text-overflow: ellipsis;
}

.project-overview__dataset-list {
  display: grid;
  gap: 4px;
  overflow-wrap: anywhere;
}

.project-overview__dataset-link {
  color: rgb(var(--v-theme-primary));
  text-decoration: none;
  overflow-wrap: anywhere;
}

.project-overview__dataset-link:hover,
.project-overview__dataset-link:focus-visible {
  text-decoration: underline;
}

.project-overview__design-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.project-overview__design-branch {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 4px;
  background: rgba(var(--v-theme-surface-variant), 0.8);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
}

.project-overview__design-fact-link {
  display: inline-flex;
  align-items: center;
  max-width: 100%;
  overflow: hidden;
  padding: 0;
  border: 0;
  color: rgb(var(--v-theme-primary));
  background: transparent;
  cursor: pointer;
  font: inherit;
  font-weight: 650;
  gap: 4px;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-overview__design-snapshot {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  padding: 2px 6px;
  border: 1px solid rgba(var(--v-border-color), 0.52);
  border-radius: 4px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 12px;
  text-overflow: ellipsis;
  vertical-align: middle;
  white-space: nowrap;
}

.project-overview__design-fact-secondary {
  margin-left: 6px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 11px;
}

.project-overview__design-code-hint {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  line-height: 1.5;
}

.project-overview__design-card-loading {
  padding: 18px;
}

.project-overview__design-card-empty {
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 132px;
  padding: 20px 18px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 13px;
  text-align: center;
  gap: 8px;
}

.project-overview__design-card-empty--code {
  align-items: center;
  justify-content: center;
  flex-direction: column;
  min-height: 132px;
  padding: 20px 18px;
  gap: 8px;
}

.project-overview__design-card-empty-title {
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  font-weight: 600;
}

.project-overview__design-card-empty--code .project-overview__design-code-hint {
  width: 100%;
}

.project-overview__design-muted {
  color: rgba(var(--v-theme-on-surface), 0.56);
}

.project-overview__resource-warning {
  align-items: center;
  border: 1px solid rgba(var(--v-theme-warning), 0.58);
  background: rgba(var(--v-theme-warning), 0.08);
}

.project-overview__warning-copy {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  min-width: 0;
  gap: 2px 10px;
}

.project-overview__warning-copy strong {
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  font-weight: 650;
}

.project-overview__warning-copy span {
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12.5px;
  line-height: 1.45;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

@container project-overview (min-width: 681px) and (max-width: 1050px) {
  .project-overview__design-cards {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .project-overview__design-card--code {
    grid-column: 1 / -1;
  }
}

@container project-overview (max-width: 680px) {
  .project-overview__design-cards {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 600px) {
  .project-overview {
    gap: 14px;
  }

  .project-overview__stats-grid {
    gap: 0;
  }

  .project-overview__stat-card {
    justify-items: center;
    min-height: 96px;
    padding: 8px 4px;
    border: 0;
    border-right: 1px solid rgba(var(--v-border-color), 0.35);
    border-radius: 0;
    background: transparent;
    text-align: center;
  }

  .project-overview__stat-head {
    flex-direction: column-reverse;
    justify-content: center;
    gap: 4px;
  }

  .project-overview__stat-card:last-child {
    border-right: 0;
  }

  .project-overview__stat-icon {
    width: 26px;
    height: 26px;
  }

  .project-overview__stat-value {
    font-size: 20px;
  }

  .project-overview__stat-label,
  .project-overview__stat-copy small {
    max-width: 100%;
    font-size: 12px;
  }

  .project-overview__stat-copy small {
    font-size: 11px;
  }

  .project-overview__stat-value--desktop,
  .project-overview__stat-label--desktop,
  .project-overview__stat-note--desktop {
    display: none;
  }

  .project-overview__stat-value--mobile,
  .project-overview__stat-label--mobile,
  .project-overview__stat-note--mobile {
    display: block;
    max-width: 100%;
  }

  .project-overview__design-cards {
    gap: 10px;
  }

  .project-overview__design-card,
  .project-overview__design-card--empty {
    min-height: 0;
  }

  .project-overview__design-card-heading {
    min-height: 50px;
    padding: 9px 12px;
  }

  .project-overview__design-card-title {
    gap: 7px;
  }

  .project-overview__design-card-title h2 {
    font-size: 14px;
  }

  .project-overview__design-card-body {
    padding: 14px 12px;
  }

  .project-overview__design-facts {
    margin: 14px 0;
    gap: 9px;
  }

  .project-overview__design-facts > div {
    grid-template-columns: minmax(64px, 0.72fr) minmax(0, 1.28fr);
    gap: 8px;
  }

  .project-overview__design-facts dt,
  .project-overview__design-facts dd {
    font-size: 12px;
  }

  .project-overview__design-code-hint {
    min-height: 0;
    font-size: 12px;
  }

  .project-overview__design-card-empty {
    min-height: 110px;
    padding-block: 18px;
  }

  .project-overview__design-card-empty--code {
    padding: 14px 12px;
  }

  .project-overview__resource-warning {
    align-items: flex-start;
    grid-template-areas: "prepend content" "prepend append";
    grid-template-columns: auto minmax(0, 1fr);
  }

  .project-overview__resource-warning :deep(.v-alert__append) {
    margin: 12px 0 0;
    justify-self: start;
  }
}
</style>
