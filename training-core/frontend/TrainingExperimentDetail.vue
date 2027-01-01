<template>
  <v-container fluid class="training-experiment-detail">
    <nav
      v-if="exp"
      class="training-experiment-detail__breadcrumbs"
      :aria-label="t('training_core.experimentDetail.breadcrumbs.ariaLabel', '实验层级')"
    >
      <button
        type="button"
        class="training-experiment-detail__breadcrumb-link"
        @click="router.push('/plugins/training-core/projects')"
      >
        {{ t('training_core.experimentDetail.breadcrumbs.projects', '训练项目') }}
      </button>
      <v-icon icon="mdi-chevron-right" size="16" aria-hidden="true" />
      <button
        v-if="project?.name"
        type="button"
        class="training-experiment-detail__breadcrumb-link training-experiment-detail__breadcrumb-link--project"
        :title="project.name"
        @click="goBack({ forceFallback: true })"
      >
        {{ project.name }}
      </button>
      <v-icon v-if="project?.name" icon="mdi-chevron-right" size="16" aria-hidden="true" />
      <span>{{ t('training_core.experimentDetail.breadcrumbs.experiment', '实验') }}</span>
      <v-icon icon="mdi-chevron-right" size="16" aria-hidden="true" />
      <span class="training-experiment-detail__breadcrumb-current" :title="exp.name">{{ exp.name }}</span>
    </nav>
    <ExperimentDetailHeader :experiment="exp" :loading="loading" :failed="Boolean(loadError)" :deleting="deleting"
      :can-read-jobs="canReadJobs" :can-submit="canSubmitJob" :can-delete="canWriteExperiment"
      :created-at="formatTime(exp?.created_at)" :status="experimentStatus" :sources="sourceMetadata"
      @back="goBack({ forceFallback: true })" @refresh="load" @submit="goSubmit" @delete="onDelete" />

    <v-alert v-if="loadError" type="error" variant="tonal" class="training-experiment-detail__load-error" role="alert">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn variant="text" color="error" :loading="loading" @click="load">
          {{ t('training_core.common.actions.retry') }}
        </v-btn>
      </div>
    </v-alert>

    <v-tabs v-model="activeTab" class="training-experiment-detail__tabs" color="primary" hide-slider density="compact" show-arrows>
      <v-tab value="overview">
        <v-icon start size="17">mdi-view-dashboard-outline</v-icon>
        {{ t('training_core.experimentDetail.tabs.overview', '概览') }}
      </v-tab>
      <v-tab v-if="canReadJobs" value="jobs">
        <v-icon start size="17">mdi-play-circle-outline</v-icon>
        {{ t('training_core.experimentDetail.tabs.jobs', '训练任务') }}
        <span v-if="jobs.length" class="training-experiment-detail__tab-count">{{ jobs.length }}</span>
      </v-tab>
      <v-tab v-if="canReadTracking" value="tracking">
        <v-icon start size="17">mdi-chart-line</v-icon>
        {{ t('training_core.experimentDetail.tabs.tracking', '实验记录') }}
      </v-tab>
      <v-tab v-if="canReadReports" value="reports">
        <v-icon start size="17">mdi-file-chart-outline</v-icon>
        {{ t('training_core.experimentDetail.tabs.reports', '报告') }}
      </v-tab>
    </v-tabs>

    <section v-show="activeTab === 'overview' && !loadError" class="training-experiment-detail__overview">
      <v-card variant="outlined" class="training-experiment-detail__metrics-card">
        <v-card-text class="training-experiment-detail__metrics-body">
          <div
            class="training-experiment-detail__metrics"
            :aria-label="t('training_core.experimentDetail.overview.metrics.ariaLabel', '实验任务统计')"
          >
            <div v-for="metric in overviewMetrics" :key="metric.key" class="training-experiment-detail__metric">
              <v-avatar :color="metric.color" variant="tonal" size="34" rounded="lg"><v-icon :icon="metric.icon" size="18" /></v-avatar>
              <div class="training-experiment-detail__metric-copy">
                <div class="training-experiment-detail__metric-label">{{ metric.label }}</div>
                <strong class="training-experiment-detail__metric-value">{{ metric.value }}</strong>
              </div>
            </div>
          </div>
        </v-card-text>
      </v-card>

      <div class="training-experiment-detail__overview-grid" :class="{ 'training-experiment-detail__overview-grid--single': !canReadJobs }">
        <v-card variant="outlined" class="training-experiment-detail__panel training-experiment-detail__recent-card">
          <div class="training-experiment-detail__panel-header">
            <h3>{{ t('training_core.experimentDetail.overview.recentJobs', '最近训练任务') }}</h3>
            <v-btn v-if="recentJobs.length" size="small" variant="text" color="primary" append-icon="mdi-arrow-right" @click="activeTab = 'jobs'">
              {{ t('training_core.experimentDetail.overview.viewAllJobs', '查看全部任务') }}
            </v-btn>
          </div>
          <v-card-text class="training-experiment-detail__panel-body">
            <div v-if="!canReadJobs" class="training-experiment-detail__overview-empty">
              <v-icon icon="mdi-lock-outline" size="24" />
              <span>{{ t('training_core.experimentDetail.overview.jobReadUnavailable', '当前账号无权读取训练任务，因此不显示任务统计、状态和动态。') }}</span>
            </div>
            <div v-else-if="loading" class="text-body-2 text-medium-emphasis py-4">{{ t('training_core.common.loading', '加载中...') }}</div>
            <div v-else-if="recentJobs.length === 0" class="training-experiment-detail__overview-empty">
              <StateIllustration name="no-training-jobs" :width="112" />
              <span>{{ t('training_core.experimentDetail.overview.noJobs', '尚无训练任务') }}</span>
              <v-btn v-if="canSubmitJob" size="small" color="primary" variant="tonal" rounded="lg" @click="goSubmit">{{ t('training_core.experimentDetail.actions.submitFirstJob', '提交第一个任务') }}</v-btn>
            </div>
            <template v-else>
              <div class="training-experiment-detail__recent-cards">
                <ExperimentJobCard v-for="item in recentJobs" :key="item.id" :job="item" :name="jobDisplayName(item)"
                  :created-at="formatCompactTime(item)" :time-label="t('training_core.experimentDetail.overview.headers.updated', '最近更新')"
                  :secondary="formatGpuSummary(item)" :secondary-label="t('training_core.experimentDetail.overview.headers.gpu', 'GPU 请求')"
                  :facts="[
                    { key: 'env', label: t('training_core.experimentDetail.overview.headers.envShort', '环境'), value: formatConfiguredResource(item, 'env') },
                    { key: 'dataset', label: t('training_core.experimentDetail.overview.headers.datasetShort', '数据集'), value: formatConfiguredResource(item, 'dataset') },
                  ]"
                  :can-archive="false" :busy="loading || archiving" @details="goJob(item.id)">
                  <template v-if="jobDiagnosis(item).available" #footnote>
                    <button type="button" class="training-experiment-detail__diagnosis-hint text-primary text-caption" data-test="experiment-diagnosis-mobile" @click="goJobDiagnosis(item.id)">{{ diagnosisHint(item) }}</button>
                  </template>
                </ExperimentJobCard>
              </div>
              <v-table density="compact" class="training-experiment-detail__overview-table sm-list-table sm-list-table--pinned-actions">
                <thead>
                  <tr>
                    <th class="training-experiment-detail__overview-column-task">{{ t('training_core.experimentDetail.overview.headers.task', '任务名称') }}</th>
                    <th>{{ t('training_core.experimentDetail.jobs.headers.state', '状态') }}</th>
                    <th>{{ t('training_core.experimentDetail.overview.headers.envPreset', '环境预设') }}</th>
                    <th>{{ t('training_core.experimentDetail.overview.headers.dataset', '数据集') }}</th>
                    <th>{{ t('training_core.experimentDetail.overview.headers.gpu', 'GPU 请求') }}</th>
                    <th class="training-experiment-detail__overview-column-started">{{ t('training_core.experimentDetail.overview.headers.started', '开始时间') }}</th>
                    <th class="training-experiment-detail__overview-column-updated">{{ t('training_core.experimentDetail.overview.headers.updated', '最近更新') }}</th>
                    <th class="text-start">{{ t('training_core.experimentDetail.jobs.headers.actions', '操作') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in recentJobs" :key="item.id">
                    <td class="training-experiment-detail__job-name training-experiment-detail__overview-column-task" :title="jobDisplayName(item)">{{ jobDisplayName(item) }}</td>
                    <td>
                      <JobStateBadge :state="item.state" />
                      <button v-if="jobDiagnosis(item).available" type="button" class="training-experiment-detail__diagnosis-hint text-primary text-caption" data-test="experiment-diagnosis-desktop" @click="goJobDiagnosis(item.id)">{{ diagnosisHint(item) }}</button>
                    </td>
                    <td>
                      <span class="training-experiment-detail__overview-resource-value" :title="formatConfiguredResource(item, 'env')">{{ formatConfiguredResource(item, 'env') }}</span>
                    </td>
                    <td>
                      <span class="training-experiment-detail__overview-resource-value" :title="formatConfiguredResource(item, 'dataset')">{{ formatConfiguredResource(item, 'dataset') }}</span>
                    </td>
                    <td>
                      <span>{{ formatGpuSummary(item) }}</span>
                    </td>
                    <td class="training-experiment-detail__overview-column-started">{{ formatTime(item.started_at) }}</td>
                    <td class="training-experiment-detail__overview-column-updated">{{ formatRecentTime(item) }}</td>
                    <td class="text-start"><ExperimentJobRowActions :can-archive="false" :busy="loading || archiving" @details="goJob(item.id)" /></td>
                  </tr>
                </tbody>
              </v-table>
            </template>
          </v-card-text>
        </v-card>

        <v-card v-if="canReadJobs" variant="outlined" class="training-experiment-detail__panel training-experiment-detail__activity-card">
          <div class="training-experiment-detail__panel-header">
            <h3>{{ t('training_core.experimentDetail.overview.activity', '最新动态') }}</h3>
            <v-btn size="small" variant="text" color="primary" @click="activeTab = 'jobs'">{{ t('training_core.experimentDetail.overview.viewAll', '查看全部') }}</v-btn>
          </div>
          <v-card-text class="training-experiment-detail__panel-body">
            <div v-if="recentActivities.length === 0" class="training-experiment-detail__overview-empty">{{ t('training_core.experimentDetail.overview.noActivity', '任务产生后，这里会显示真实状态变化。') }}</div>
            <v-list v-else density="compact" class="training-experiment-detail__activity-list pa-0">
              <v-list-item v-for="item in recentActivities" :key="item.id" class="training-experiment-detail__activity-item" @click="goJob(item.id)">
                <template #prepend><v-icon :color="statePresentation(item.state).color" :icon="statePresentation(item.state).icon" size="18" /></template>
                <v-list-item-title class="training-experiment-detail__activity-title">{{ statePresentation(item.state).label }}</v-list-item-title>
                <v-list-item-subtitle class="training-experiment-detail__activity-meta">{{ jobDisplayName(item) }} · {{ formatRecentTime(item) }}</v-list-item-subtitle>
              </v-list-item>
            </v-list>
          </v-card-text>
        </v-card>
      </div>
    </section>

    <v-card v-if="canReadTracking" v-show="activeTab === 'tracking'" variant="outlined" class="mt-4">
      <v-card-title class="text-subtitle-1 d-flex align-center flex-wrap ga-2">
        <v-icon start>mdi-chart-line</v-icon>
        {{ t('training_core.experimentDetail.analysis.title', '实验分析') }}
        <v-spacer />
        <v-btn
          size="small"
          variant="text"
          prepend-icon="mdi-chart-timeline-variant"
          :disabled="!exp"
          @click="goRunTracking"
        >{{ t('training_core.experimentDetail.actions.openRunTracking', '打开实验记录') }}</v-btn>
        <v-tooltip v-if="canReadJobs" :text="t('training_core.experimentDetail.analysis.compareHint', '按已勾选任务重新生成排行、曲线、差异和 Checkpoint 建议')">
          <template #activator="{ props: tooltipProps }">
            <v-btn
              v-bind="tooltipProps"
              data-help-id="training.experiment.compare"
              size="small"
              :color="selectedJobIds.length > 0 ? 'primary' : undefined"
              :variant="selectedJobIds.length > 0 ? 'flat' : 'tonal'"
              prepend-icon="mdi-compare"
              :loading="analysisLoading"
              :disabled="selectedJobIds.length === 0 || loading || Boolean(loadError)"
              @click="loadAnalysis"
            >{{ t('training_core.experimentDetail.actions.compare', '更新对比') }}</v-btn>
          </template>
        </v-tooltip>
      </v-card-title>
      <v-card-text>
        <div v-if="!canReadJobs" class="training-experiment-detail__overview-empty">
          <v-icon icon="mdi-lock-outline" size="28" />
          <span>{{ t('training_core.experimentDetail.analysis.jobReadUnavailable', '需要训练任务读取权限才能比较任务指标。') }}</span>
        </div>
        <template v-else>
          <div class="training-experiment-detail__analysis-controls">
            <v-text-field
              v-model.trim="metricFilter"
              density="compact"
              variant="outlined"
              :label="t('training_core.experimentDetail.analysis.metricFilter', '指标过滤')"
              :placeholder="t('training_core.experimentDetail.analysis.metricFilterPlaceholder', '例如 loss,accuracy')"
              clearable
              hide-details
            />
            <v-tooltip :text="t('training_core.experimentDetail.analysis.selectedHint', '在下方勾选需要对比的任务，或在「训练任务」列表勾选后跳转对比（最多 {max} 个）', { max: maxCompareJobs })">
              <template #activator="{ props: tooltipProps }">
                <v-chip
                  v-bind="tooltipProps"
                  data-help-id="training.experiment.compare-selection"
                  size="small"
                  prepend-icon="mdi-checkbox-marked-circle-outline"
                  :color="selectedJobIds.length > 0 ? 'primary' : undefined"
                  variant="tonal"
                >
                  {{ t('training_core.experimentDetail.analysis.selectedCount', '已选择 {count}/{max} 个任务', { count: selectedJobIds.length, max: maxCompareJobs }) }}
                </v-chip>
              </template>
            </v-tooltip>
          </div>

          <section v-if="!loading && jobs.length === 0" class="training-experiment-detail__picker training-experiment-detail__picker--empty mb-4">
            <div class="text-body-2 text-medium-emphasis">
              {{ t('training_core.experimentDetail.analysis.pickerEmpty', '当前实验暂无训练任务，提交任务后即可在此对比指标曲线。') }}
            </div>
            <v-btn
              v-if="canSubmitJob"
              size="small"
              color="primary"
              variant="tonal"
              prepend-icon="mdi-send"
              :disabled="!exp || Boolean(loadError)"
              @click="goSubmit"
            >
              {{ t('training_core.experimentDetail.actions.submitFirstJob', '提交第一个任务') }}
            </v-btn>
          </section>

          <section v-else-if="jobs.length > 0" class="training-experiment-detail__picker mb-4">
            <header class="training-experiment-detail__picker-header">
              <div class="d-flex align-center flex-wrap ga-2">
                <span class="text-subtitle-2 font-weight-medium">
                  {{ t('training_core.experimentDetail.analysis.pickerTitle', '选择对比任务') }}
                </span>
                <v-btn
                  size="x-small"
                  color="primary"
                  variant="tonal"
                  prepend-icon="mdi-auto-fix"
                  :disabled="loading || Boolean(loadError)"
                  @click="selectRecentJobsForAnalysis"
                >
                  {{ t('training_core.experimentDetail.analysis.selectRecent', '一键选择最近任务') }}
                </v-btn>
                <v-btn
                  v-if="selectedJobIds.length > 0"
                  size="x-small"
                  variant="text"
                  :disabled="loading"
                  @click="clearAnalysisSelection"
                >
                  {{ t('training_core.experimentDetail.analysis.clearSelection', '清空') }}
                </v-btn>
              </div>
              <div class="d-flex align-center flex-wrap ga-2">
                <v-text-field
                  v-if="jobs.length > 6"
                  v-model.trim="analysisJobSearch"
                  class="training-experiment-detail__picker-search"
                  density="compact"
                  variant="outlined"
                  prepend-inner-icon="mdi-magnify"
                  :placeholder="t('training_core.experimentDetail.analysis.pickerSearchPlaceholder', '筛选任务名或状态')"
                  clearable
                  hide-details
                />
                <v-btn
                  size="x-small"
                  variant="text"
                  append-icon="mdi-arrow-right"
                  @click="activeTab = 'jobs'"
                >
                  {{ t('training_core.experimentDetail.analysis.goToJobsTab', '前往任务列表') }}
                </v-btn>
              </div>
            </header>

            <div class="training-experiment-detail__picker-grid">
              <button
                v-for="job in filteredAnalysisJobs"
                :key="job.id"
                type="button"
                class="training-experiment-detail__picker-item"
                :class="{ 'training-experiment-detail__picker-item--selected': selectedJobIds.includes(job.id) }"
                :aria-pressed="selectedJobIds.includes(job.id)"
                :disabled="!selectedJobIds.includes(job.id) && (selectedJobIds.length >= maxCompareJobs || loading)"
                @click="toggleJobSelection(job.id)"
              >
                <v-icon
                  size="18"
                  :color="selectedJobIds.includes(job.id) ? 'primary' : undefined"
                  :icon="selectedJobIds.includes(job.id) ? 'mdi-checkbox-marked' : 'mdi-checkbox-blank-outline'"
                />
                <span class="training-experiment-detail__picker-name" :title="jobDisplayName(job)">
                  {{ jobDisplayName(job) }}
                </span>
                <v-chip size="x-small" :color="statePresentation(job.state).color" variant="tonal">
                  {{ statePresentation(job.state).label }}
                </v-chip>
                <span class="training-experiment-detail__picker-time">
                  {{ formatCompactTime(job) }}
                </span>
              </button>
            </div>
          </section>

        <div v-if="analysisLoading" class="text-center py-6 text-body-2 text-medium-emphasis">{{ t('training_core.experimentDetail.analysis.loading', '分析中...') }}</div>
        <v-alert v-else-if="analysisError" type="error" variant="tonal">
          {{ analysisError }}
          <template #append><v-btn variant="text" :disabled="loading || Boolean(loadError)" @click="loadAnalysis">{{ t('training_core.common.actions.retry') }}</v-btn></template>
        </v-alert>
        <div v-else-if="!analysis" class="training-experiment-detail__analysis-empty">
          <div class="text-body-2 text-medium-emphasis">
            {{ selectedJobIds.length > 0
              ? t('training_core.experimentDetail.analysis.compareReadyHint', '已选 {count} 个任务，点击下方按钮生成对比分析。', { count: selectedJobIds.length })
              : t('training_core.experimentDetail.analysis.emptyHint', '选择任务后生成指标曲线、参数差异和最佳 checkpoint 建议') }}
          </div>
          <v-btn
            v-if="selectedJobIds.length > 0"
            size="small"
            color="primary"
            variant="flat"
            prepend-icon="mdi-compare"
            :loading="analysisLoading"
            :disabled="loading || Boolean(loadError)"
            @click="loadAnalysis"
          >
            {{ t('training_core.experimentDetail.actions.compare', '更新对比') }}
          </v-btn>
          <v-btn
            v-else-if="jobs.length > 0"
            size="small"
            color="primary"
            variant="tonal"
            prepend-icon="mdi-auto-fix"
            :disabled="loading || Boolean(loadError)"
            @click="selectRecentJobsForAnalysis"
          >
            {{ t('training_core.experimentDetail.analysis.selectRecent', '一键选择最近任务') }}
          </v-btn>
        </div>
        <template v-else>
          <div class="training-experiment-detail__analysis-grid">
            <section data-help-id="training.experiment.best-jobs">
              <h3 class="text-subtitle-2 mb-2">{{ t('training_core.experimentDetail.analysis.bestJobs', '最佳任务') }}</h3>
              <div v-if="metricRankings.length" class="training-experiment-detail__ranking-list">
                <article v-for="metric in metricRankings" :key="metric.name" class="training-experiment-detail__ranking-item">
                  <div class="training-experiment-detail__ranking-name">
                    <strong :title="metric.name">{{ metric.name }}</strong>
                    <v-chip size="x-small" variant="tonal">
                      {{ metric.direction === 'minimize' ? t('training_core.experimentDetail.analysis.lowerBetter', '越低越好') : t('training_core.experimentDetail.analysis.higherBetter', '越高越好') }}
                    </v-chip>
                  </div>
                  <button type="button" class="training-experiment-detail__job-link" :title="jobLabelById(metric.best_job_id)" @click="goJob(metric.best_job_id || '')">
                    <code>{{ jobLabelById(metric.best_job_id) }}</code>
                  </button>
                  <strong class="training-experiment-detail__ranking-value">{{ formatMetricValue(metric.items?.[0]?.value) }}</strong>
                </article>
              </div>
              <div v-else class="text-body-2 text-medium-emphasis py-3">{{ t('training_core.experimentDetail.analysis.noRankings', '暂无可排名指标') }}</div>
            </section>

            <section data-help-id="training.experiment.anomalies">
              <h3 class="text-subtitle-2 mb-2">{{ t('training_core.experimentDetail.analysis.anomalies', '异常标记') }}</h3>
              <v-tooltip v-for="item in analysis.anomalies || []" :key="`${item.job_id}-${item.type}`" :text="anomalyDescription(item)">
                <template #activator="{ props: tooltipProps }">
                  <v-chip
                    v-bind="tooltipProps"
                    size="small"
                    :color="item.severity === 'error' ? 'error' : 'warning'"
                    variant="tonal"
                    class="me-1 mb-1"
                    @click="goJob(item.job_id)"
                  >{{ anomalyLabel(item.type) }} · {{ jobLabelById(item.job_id) }}</v-chip>
                </template>
              </v-tooltip>
              <span v-if="!(analysis.anomalies || []).length" class="text-body-2 text-medium-emphasis">{{ t('training_core.experimentDetail.analysis.noAnomalies', '暂无异常') }}</span>
            </section>
          </div>

          <section data-help-id="training.experiment.metric-curves" class="mt-4">
            <h3 class="text-subtitle-2 mb-2">{{ t('training_core.experimentDetail.analysis.metricCurves', '指标曲线') }}</h3>
            <div class="training-experiment-detail__metric-grid">
              <MetricComparisonChart
                v-for="group in groupedMetricSeries"
                :key="group.name"
                :metric-name="group.name"
                :series="group.series"
                :job-labels="jobLabels"
              />
              <div v-if="groupedMetricSeries.length === 0" class="text-body-2 text-medium-emphasis">{{ t('training_core.experimentDetail.analysis.noMetricCurves', '暂无指标曲线') }}</div>
            </div>
          </section>

          <section class="mt-4">
            <h3 class="text-subtitle-2 mb-2">{{ t('training_core.experimentDetail.analysis.diffFields', '差异字段') }}</h3>
              <v-table density="compact" class="training-experiment-detail__diff-table">
                <thead>
                  <tr>
                    <th>{{ t('training_core.experimentDetail.analysis.field', '字段') }}</th>
                    <th v-for="jobId in analysis.selected_job_ids || []" :key="jobId" :title="jobLabelById(jobId)">{{ jobLabelById(jobId) }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="diff in analysis.diffs || []" :key="diff.field">
                  <td>{{ diffFieldLabel(diff.field) }}</td>
                  <td v-for="jobId in analysis.selected_job_ids || []" :key="jobId" class="text-caption">
                    <span :title="fullDiffValue(diff.field, diff.values[jobId])">{{ formatDiffValue(diff.field, diff.values[jobId]) }}</span>
                  </td>
                  </tr>
                <tr v-if="!(analysis.diffs || []).length"><td :colspan="Math.max(2, (analysis.selected_job_ids || []).length + 1)" class="text-medium-emphasis">{{ t('training_core.experimentDetail.analysis.noDiffs', '所选任务关键参数一致') }}</td></tr>
                </tbody>
              </v-table>
          </section>

          <section class="mt-4">
            <h3 class="text-subtitle-2 mb-2">{{ t('training_core.experimentDetail.analysis.checkpointRecommendations', 'Checkpoint 推荐') }}</h3>
              <v-table density="compact">
                <thead>
                  <tr>
                    <th>{{ t('training_core.experimentDetail.analysis.job', '任务') }}</th>
                    <th>{{ t('training_core.experimentDetail.analysis.checkpoint', 'Checkpoint') }}</th>
                    <th>{{ t('training_core.experimentDetail.analysis.metric', '指标') }}</th>
                    <th>{{ t('training_core.experimentDetail.analysis.object', '文件') }}</th>
                    <th class="text-end">{{ t('training_core.experimentDetail.jobs.headers.actions', '操作') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in analysis.job_summaries || []" :key="row.id">
                  <td><v-btn variant="text" size="small" :title="jobLabelById(row.id)" @click.stop="goJob(row.id)">{{ jobLabelById(row.id) }}</v-btn></td>
                  <td>
                    <span v-if="row.recommended_checkpoint && row.recommended_checkpoint.step !== undefined">{{ t('training_core.experimentDetail.analysis.checkpointStep', 'step {step}', { step: row.recommended_checkpoint.step }) }}</span>
                    <span v-else>{{ emptyText }}</span>
                    <v-chip v-if="row.recommended_checkpoint?.is_best" size="x-small" color="success" variant="tonal" class="ms-1">{{ t('training_core.experimentDetail.analysis.bestCheckpoint', '最佳') }}</v-chip>
                    <v-chip v-else-if="row.recommended_checkpoint?.is_latest" size="x-small" color="primary" variant="tonal" class="ms-1">{{ t('training_core.experimentDetail.analysis.latestCheckpoint', '最新') }}</v-chip>
                  </td>
                  <td>{{ checkpointMetric(row.recommended_checkpoint) }}</td>
                  <td class="training-experiment-detail__object-key" :title="checkpointObjectTitle(row.recommended_checkpoint)">{{ checkpointObjectLabel(row.recommended_checkpoint) }}</td>
                  <td class="text-end"><v-btn icon="mdi-open-in-new" size="small" variant="text" :title="t('training_core.experimentDetail.analysis.openCheckpoint', '打开任务 Checkpoint')" @click.stop="goJobCheckpoint(row.id)" /></td>
                  </tr>
              </tbody>
            </v-table>
          </section>
          </template>
        </template>
      </v-card-text>
    </v-card>

    <v-card v-if="canReadJobs" v-show="activeTab === 'jobs'" variant="outlined" class="mt-4">
      <v-card-text>
        <header class="training-experiment-detail__jobs-header">
          <div>
            <span class="text-subtitle-1">{{ t('training_core.experimentDetail.jobs.title', '训练任务') }}</span>
            <span v-if="!loading && !loadError" class="text-caption text-medium-emphasis ms-2">{{ jobsCountLabel }}</span>
          </div>
          <div class="training-experiment-detail__jobs-actions">
            <v-btn
              v-if="canReadTracking && selectedJobIds.length > 0"
              size="small"
              color="primary"
              variant="tonal"
              prepend-icon="mdi-chart-line"
              @click="goCompareSelectedJobs"
            >
              {{ t('training_core.experimentDetail.analysis.compareSelectedJobs', '去对比已选 ({count})', { count: selectedJobIds.length }) }}
            </v-btn>
            <v-text-field
              v-model.trim="jobSearch"
              :disabled="loading || Boolean(loadError)"
              :loading="contactSearchPending"
              :error-messages="contactSearchError ? [t('training_core.experimentDetail.jobs.contactSearchFailed', '邮箱搜索失败，请重试')] : []"
              data-help-id="training.experiment.job-search"
              class="training-experiment-detail__job-search"
              density="compact"
              variant="outlined"
              prepend-inner-icon="mdi-magnify"
              :label="t('training_core.experimentDetail.jobs.search', '搜索任务')"
              :placeholder="t('training_core.experimentDetail.jobs.searchPlaceholder', '入口、状态或提交人')"
              clearable
              hide-details="auto"
            />
          </div>
        </header>

        <div v-if="loading" class="text-center py-6 text-body-2 text-medium-emphasis">{{ t('training_core.common.loading', '加载中...') }}</div>
        <div v-else-if="!loadError && jobs.length === 0" class="training-experiment-detail__empty">
          <StateIllustration name="no-training-jobs" :width="164" />
          <p class="text-body-2 text-medium-emphasis mt-2 mb-0">{{ t('training_core.experimentDetail.jobs.empty', '还没有训练任务') }}</p>
          <v-btn v-if="canSubmitJob" class="mt-2" size="small" color="primary" prepend-icon="mdi-send" @click="goSubmit">{{ t('training_core.experimentDetail.actions.submitFirstJob', '提交第一个任务') }}</v-btn>
        </div>
        <ExperimentJobTable v-else-if="!loadError" :jobs="filteredJobs" :selected-ids="selectedJobIds" :max-selection="maxCompareJobs" :can-compare="canReadTracking"
          :busy="loading || archiving" :can-archive="canArchive" :job-name="jobDisplayName" :hours="formatHours" :time="formatTime"
          :page="jobList.page.value" :page-size="jobList.pageSize.value" :sort-by="jobList.sortBy.value" :descending="jobList.descending.value"
          @change="jobList.change" @details="goJob" @archive="requestArchive" @select="toggleJobSelection" />
      </v-card-text>
    </v-card>

    <ExperimentReportsPanel
      v-if="canReadReports && exp"
      ref="reportsPanel"
      v-show="activeTab === 'reports'"
      :project-id="exp.project_id"
      :experiment-id="exp.id"
      :experiment-name="exp.name"
      :active="activeTab === 'reports'"
      :can-write="canWriteReports"
      :can-read-tracking="canReadTracking"
      @open-workspace="goReports"
    />
    <v-card v-else-if="canReadReports" v-show="activeTab === 'reports'" variant="outlined" class="training-experiment-detail__reports-card mt-4">
      <v-card-text class="d-flex flex-column flex-sm-row align-sm-center ga-3 py-5">
        <v-avatar color="primary" variant="tonal" size="48"><v-icon icon="mdi-file-document-multiple-outline" /></v-avatar>
        <div>
          <div class="text-subtitle-1">{{ t('training_core.experimentDetail.reports.title', '实验报告') }}</div>
          <div class="text-body-2 text-medium-emphasis">{{ t('training_core.experimentDetail.reports.description', '查看和管理基于实验与运行记录生成的报告。') }}</div>
        </div>
        <v-spacer />
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-open-in-new" :disabled="!exp" @click="goReports">
          {{ t('training_core.experimentDetail.reports.open', '打开报告工作区') }}
        </v-btn>
      </v-card-text>
    </v-card>

    <v-dialog v-if="canSubmitJob" v-model="archiveDialog" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_core.experimentDetail.jobs.archiveDialog.title', '从实验列表移除任务') }}</v-card-title>
        <v-card-text>{{ t('training_core.experimentDetail.jobs.archiveDialog.description', '仅隐藏任务记录，日志、指标、产物和审计仍会保留。') }}</v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="archiving" @click="archiveDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="warning" :loading="archiving" :disabled="archiving || loading" @click="archiveSelectedJob">{{ t('training_core.experimentDetail.jobs.actions.archive', '从列表移除') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import JobStateBadge from './components/JobStateBadge.vue'
import MetricComparisonChart, { type ComparisonMetricSeries } from './components/MetricComparisonChart.vue'
import ExperimentDetailHeader from './components/ExperimentDetailHeader.vue'
import ExperimentJobRowActions from './components/ExperimentJobRowActions.vue'
import ExperimentJobTable from './components/ExperimentJobTable.vue'
import ExperimentJobCard from './components/ExperimentJobCard.vue'
import { useExperimentJobArchive } from './composables/useExperimentJobArchive.ts'
import { useTrainingRealtimeStream } from './composables/useTrainingRealtimeStream.ts'
import { sameUuid, standardUuid } from './utils/uuid.ts'
import { useExperimentCatalog } from './composables/useExperimentCatalog.ts'
import { readExperimentSubmitterEmailMatches, useExperimentJobListQuery } from './composables/useExperimentJobListQuery.ts'
import { useExperimentAnalysis } from './composables/useExperimentAnalysis.ts'
import { parseExperimentTab } from './composables/experimentTabs.ts'
import type { TrainingJobListItem } from './types/experimentDetail.ts'
import { trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { parseJobDiagnosis, type JobDiagnosisSummary } from './composables/jobDiagnosis.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { joinDatasetLabels, parseJobResourceLabels, repositoryDisplayName } from './composables/experimentJobLabels.ts'
import { latestSubmittedJob, jobActivityTime, gpuSummary } from './composables/experimentJobPresentation.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

const route = useRoute()
const router = useRouter()
const { apiCall, confirm, showSuccess, showInfo, showError, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

type MetricDirection = 'minimize' | 'maximize' | string


interface ExperimentSourceMetadata {
  key: 'repository'
  icon: string
  label: string
  value: string
  fullValue: string
}


interface MetricPoint {
  step?: number
  value: string | number
  recorded_at?: string | null
}

interface MetricSeries {
  job_id: string
  name: string
  direction: MetricDirection
  points?: MetricPoint[]
  raw_points: number
  downsampled?: boolean
}

interface RankingItem {
  job_id: string
  value?: string | number | null
}

interface MetricRanking {
  direction: MetricDirection
  best_job_id?: string | null
  items?: RankingItem[]
}

interface MetricRankingView extends MetricRanking {
  name: string
}

interface RecommendedCheckpoint {
  id?: string
  step?: number | string
  metric_name?: string | null
  metric_value?: string | number | null
  is_best?: boolean
  is_latest?: boolean
  object_key?: string | null
  name?: string | null
  logical_path?: string | null
}

interface ExperimentJobSummary {
  id: string
  state?: string
  recommended_checkpoint?: RecommendedCheckpoint | null
}

interface ExperimentAnomaly {
  job_id: string
  type: string
  severity?: string
}

interface ExperimentDiff {
  field: string
  values: Record<string, unknown>
}

interface ExperimentAnalysisResponse {
  selected_job_ids?: string[]
  job_summaries?: ExperimentJobSummary[]
  metric_series?: MetricSeries[]
  diffs?: ExperimentDiff[]
  rankings?: {
    by_metric?: Record<string, MetricRanking>
  }
  checkpoint_recommendations?: Record<string, RecommendedCheckpoint>
  anomalies?: ExperimentAnomaly[]
  limits?: {
    max_jobs?: number
    max_points_per_series?: number
  }
}

import ExperimentReportsPanel from './components/ExperimentReportsPanel.vue'

interface DeleteExperimentResponse {
  deleted?: boolean
  state?: string
  approval_id?: string
}

interface StatePresentation {
  color: 'success' | 'error' | 'warning' | 'info' | 'primary' | 'default'
  icon: string
  label: string
}

interface OverviewMetric {
  key: string
  color: StatePresentation['color']
  icon: string
  label: string
  value: number | string
}

const emptyText = '—'
const defaultMaxCompareJobs = 12

const activeTab = ref<'overview' | 'jobs' | 'tracking' | 'reports'>('overview')
const selectedJobIds = ref<string[]>([])
const metricFilter = ref('')
let scopeGeneration = 0
let destroyed = false


const expId = computed(() => trainingRouteParam(route, 'experimentId'))
const { goBack } = useTrainingPageBack({
  fallback: () => exp.value?.project_id
    ? `/plugins/training-core/projects/${exp.value.project_id}?tab=experiments`
    : '/plugins/training-core/projects',
  excludeBackPatterns: () => expId.value
    ? [`/plugins/training-core/experiments/${expId.value}/`]
    : [],
})
const canSubmitJob = computed(() => hasPermission('plugin.training-core.job.submit'))
const canWriteExperiment = computed(() => hasPermission('plugin.training-core.experiment.write'))
const canReadJobs = computed(() => hasPermission('plugin.training-core.job.read'))
const canReadTracking = computed(() => hasPermission('plugin.training-core.tracking.read'))
const canReadReports = computed(() => hasPermission('plugin.training-core.report.read'))
const canWriteReports = computed(() => hasPermission('plugin.training-core.report.write'))
const { exp, project, jobs, loading, loadError, load, readGeneration } = useExperimentCatalog({
  experimentId: expId, canReadJobs, selectedJobIds,
  onReset: () => { resetAnalysis(); archiveDialog.value = false },
  onLoaded: async () => { if (selectedJobIds.value.length) await loadAnalysis() },
})
const { analysis, analysisLoading, analysisError, loadAnalysis, resetAnalysis } = useExperimentAnalysis<ExperimentAnalysisResponse>({
  experimentId: expId, canReadJobs, canReadTracking, selectedIds: selectedJobIds, metricFilter,
  ready: computed(() => Boolean(exp.value) && !loading.value && !loadError.value), generation: readGeneration,
})
const { archiveDialog, archiving, requestArchive, archiveSelectedJob, canArchive } = useExperimentJobArchive({
  experimentId: expId, projectId: computed(() => exp.value?.project_id ?? ''), jobs,
  canSubmit: canSubmitJob, loading, generation: readGeneration, reload: load,
})
const maxCompareJobs = computed(() => {
  const value = analysis.value?.limits?.max_jobs
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? Math.min(value, defaultMaxCompareJobs) : defaultMaxCompareJobs
})
const activeJobStates = new Set(['queued', 'allocating', 'dispatching', 'running'])
const completedJobStates = new Set(['completed'])
const failedJobStates = new Set(['failed', 'cancelled', 'preempted'])
const stateCounts = computed(() => jobs.value.reduce(
  (counts, job) => {
    const state = String(job.state || '').toLowerCase()
    if (activeJobStates.has(state)) counts.active += 1
    else if (completedJobStates.has(state)) counts.completed += 1
    else if (failedJobStates.has(state)) counts.failed += 1
    return counts
  },
  { active: 0, completed: 0, failed: 0 },
))
const experimentStatus = computed<StatePresentation>(() => {
  const latest = latestSubmittedJob(jobs.value)
  if (latest) return statePresentation(latest.state)
  return { color: 'default', icon: 'mdi-clock-outline', label: t('training_core.experimentDetail.notStarted', '未开始') }
})
const overviewMetrics = computed<OverviewMetric[]>(() => [
  {
    key: 'total', color: 'primary', icon: 'mdi-format-list-bulleted',
    label: t('training_core.experimentDetail.overview.metrics.total', '总任务数'), value: canReadJobs.value ? jobs.value.length : emptyText,
  },
  {
    key: 'active', color: 'info', icon: 'mdi-play-circle-outline',
    label: t('training_core.experimentDetail.overview.metrics.active', '进行中'), value: canReadJobs.value ? stateCounts.value.active : emptyText,
  },
  {
    key: 'completed', color: 'success', icon: 'mdi-check-circle-outline',
    label: t('training_core.experimentDetail.overview.metrics.completed', '已完成'), value: canReadJobs.value ? stateCounts.value.completed : emptyText,
  },
  {
    key: 'failed', color: 'error', icon: 'mdi-alert-circle-outline',
    label: t('training_core.experimentDetail.overview.metrics.failed', '失败/取消'), value: canReadJobs.value ? stateCounts.value.failed : emptyText,
  },
])
const sourceMetadata = computed<ExperimentSourceMetadata[]>(() => {
  const metadata: ExperimentSourceMetadata[] = []
  const repository = exp.value?.git_repo?.trim() || ''
  const repositoryName = repositoryDisplayName(repository)
  if (repositoryName) {
    metadata.push({
      key: 'repository',
      icon: 'mdi-source-repository',
      label: t('training_core.experimentDetail.meta.gitRepo', 'Git 仓库'),
      value: repositoryName,
      fullValue: repositoryName,
    })
  }
  return metadata
})
const recentJobs = computed(() => [...jobs.value]
  .sort((left, right) => jobTimestamp(right) - jobTimestamp(left))
  .slice(0, 8))
const recentActivities = computed(() => recentJobs.value.slice(0, 5))
const jobList = useExperimentJobListQuery({
  jobs, active: computed(() => activeTab.value === 'jobs' && canReadJobs.value),
  ready: computed(() => Boolean(exp.value) && !loading.value && !loadError.value && !archiving.value),
  searchText: item => [jobDisplayName(item), item.state, statePresentation(item.state).label, item.submitted_by?.username, item.submitted_by?.real_name, item.submitted_by?.display_name].filter(Boolean).join(' '),
  contactSearch: async (query, signal) => {
    const detail = exp.value
    if (!detail) return new Set<string>()
    return readExperimentSubmitterEmailMatches((page, pageSignal) => apiCall<unknown>(c => c.post(
      trainingEndpoints.jobs.submitterEmailSearch(detail.id),
      { project_id: detail.project_id, query, page }, { signal: pageSignal },
    ), { silent: true }), signal)
  },
})
const { search: jobSearch, filteredJobs, contactSearchPending, contactSearchError } = jobList
const jobsCountLabel = computed(() => jobSearch.value.trim()
  ? t('training_core.experimentDetail.jobs.filteredCount', '{visible}/{total} 个', { visible: filteredJobs.value.length, total: jobs.value.length })
  : t('training_core.experimentDetail.jobs.count', '{count} 个', { count: jobs.value.length }))
const metricRankings = computed<MetricRankingView[]>(() => {
  const byMetric = analysis.value?.rankings?.by_metric || {}
  return Object.entries(byMetric).map(([name, value]) => ({
    name,
    direction: value.direction,
    best_job_id: value.best_job_id,
    items: value.items || [],
  }))
})
const jobLabels = computed<Record<string, string>>(() => Object.fromEntries(jobs.value.map((item, index) => [
  item.id,
  t('training_core.experimentDetail.analysis.jobLabel', '任务 {number} · {name}', { number: index + 1, name: jobDisplayName(item) }),
])))
const groupedMetricSeries = computed(() => {
  const groups = new Map<string, ComparisonMetricSeries[]>()
  for (const series of analysis.value?.metric_series || []) {
    const canonical = canonicalMetricName(series.name)
    const current = groups.get(canonical) || []
    const existingIndex = current.findIndex(item => item.job_id === series.job_id)
    const next: ComparisonMetricSeries = { job_id: series.job_id, points: series.points, raw_points: series.raw_points }
    if (existingIndex < 0) {
      current.push(next)
    } else if (metricSourcePriority(series.name) > metricSourcePriority((analysis.value?.metric_series || []).find(
      item => canonicalMetricName(item.name) === canonical && item.job_id === series.job_id,
    )?.name || '')) {
      current.splice(existingIndex, 1, next)
    }
    groups.set(canonical, current)
  }
  return Array.from(groups.entries()).map(([name, series]) => ({ name, series }))
})

/** 缩短 UUID 或长 ID，避免表格列被撑开。 */
function jobDisplayName(item: TrainingJobListItem): string {
  // 优先用任务名：同一入口脚本会被多个任务复用，entrypoint 无法区分。
  const name = item.name?.trim()
  if (name) return name
  const entrypoint = item.entrypoint?.trim()
  return entrypoint || t('training_core.experimentDetail.jobs.fallbackName', '未命名训练任务')
}

function jobLabelById(jobId: string | null | undefined): string {
  return (jobId && jobLabels.value[jobId]) || t('training_core.experimentDetail.jobs.fallbackName', '未命名训练任务')
}

/** 格式化 GPU 小时数。 */
function formatHours(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return emptyText
  const n = Number(value)
  if (Number.isNaN(n)) return String(value)
  return n.toFixed(2)
}

/** 格式化指标值，避免无意义的固定六位小数。 */
function formatMetricValue(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return emptyText
  const numeric = Number(value)
  if (!Number.isFinite(numeric)) return String(value)
  if (Math.abs(numeric) >= 1000 || (Math.abs(numeric) > 0 && Math.abs(numeric) < 0.001)) return numeric.toExponential(3)
  return numeric.toFixed(6).replace(/0+$/, '').replace(/\.$/, '')
}

/** 将 ISO 时间转为浏览器当前语言环境的短日期时间。 */
function formatTime(value: string | null | undefined): string {
  if (!value) return emptyText
  try {
    const d = new Date(value)
    if (Number.isNaN(d.getTime())) return value
    return d.toLocaleString(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
  } catch { return String(value) }
}

/** 按任务最后的真实生命周期时间排序，避免界面伪造“最新动态”。 */
function jobTimestamp(item: TrainingJobListItem): number {
  return jobActivityTime(item)?.timestamp ?? 0
}

/** 返回最近的真实任务生命周期时间。 */
function formatRecentTime(item: TrainingJobListItem): string {
  return formatTime(jobActivityTime(item)?.value)
}

/** 窄屏只保留月日与时分，仍来自任务真实生命周期时间。 */
function formatCompactTime(item: TrainingJobListItem): string {
  const value = jobActivityTime(item)?.value
  if (!value) return emptyText
  try {
    const d = new Date(value)
    if (Number.isNaN(d.getTime())) return value
    return d.toLocaleString(undefined, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
  } catch { return String(value) }
}

function formatGpuSummary(item: TrainingJobListItem): string {
  return gpuSummary(item.assigned_gpus, item.gpu_request, {
    unknown: t('training_core.experimentDetail.overview.gpuUnknown', '未知型号'),
    automatic: t('training_core.experimentDetail.overview.gpuAutomatic', '自动选择'),
    memory: memory => t('training_core.experimentDetail.overview.minimumMemory', '≥ {memory} GB', { memory }),
  })
}

/**
 * 环境预设 / 数据集版本列文案。
 *
 * 优先展示后端已投影的可读标签（`env_preset_version_label`、`dataset_version_labels`，
 * 均为项目归属校验后的名称，不含内部 UUID），与视觉稿的「preset v12 / animals-v3 v20240519」
 * 形态一致；仅当后端未提供标签时才回退为「已配置 / N 个数据集版本」占位。
 */
function formatConfiguredResource(item: TrainingJobListItem, kind: 'env' | 'dataset'): string {
  const labels = parseJobResourceLabels(item)
  if (kind === 'env') {
    if (labels.envLabel) return labels.envLabel
    return labels.hasEnvPresetVersion
      ? t('training_core.experimentDetail.overview.resourceConfigured.env', '已配置')
      : emptyText
  }
  if (labels.datasetLabels.length) return joinDatasetLabels(labels.datasetLabels)
  return labels.datasetVersionCount
    ? t('training_core.experimentDetail.overview.resourceConfigured.dataset', '{count} 个数据集版本', { count: labels.datasetVersionCount })
    : emptyText
}

/** 将后端状态映射为已声明的展示语义；未知状态不被伪装成成功。 */
function statePresentation(state: string): StatePresentation {
  const normalized = String(state || '').toLowerCase()
  const states: Record<string, StatePresentation> = {
    queued: { color: 'default', icon: 'mdi-clock-outline', label: t('training_core.jobStates.queued', '排队中') },
    pending_approval: { color: 'warning', icon: 'mdi-clock-alert-outline', label: t('training_core.jobStates.pendingApproval', '等待审批') },
    pending_approval_unavailable: { color: 'warning', icon: 'mdi-alert-circle-outline', label: t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用') },
    blocked_no_runner: { color: 'warning', icon: 'mdi-server-network-off', label: t('training_core.jobStates.blockedNoRunner', '等待可用运行环境') },
    allocating: { color: 'info', icon: 'mdi-cog-outline', label: t('training_core.jobStates.allocating', '分配资源中') },
    dispatching: { color: 'info', icon: 'mdi-send-outline', label: t('training_core.jobStates.dispatching', '派发中') },
    running: { color: 'success', icon: 'mdi-play-circle-outline', label: t('training_core.jobStates.running', '运行中') },
    completed: { color: 'success', icon: 'mdi-check-circle-outline', label: t('training_core.jobStates.completed', '已完成') },
    failed: { color: 'error', icon: 'mdi-alert-circle-outline', label: t('training_core.jobStates.failed', '失败') },
    cancelled: { color: 'default', icon: 'mdi-cancel', label: t('training_core.jobStates.cancelled', '已取消') },
    preempted: { color: 'warning', icon: 'mdi-pause-circle-outline', label: t('training_core.jobStates.preempted', '被抢占') },
  }
  return states[normalized] || {
    color: 'default',
    icon: 'mdi-clock-outline',
    label: t('training_core.jobStates.unknown', '未知状态'),
  }
}


/** 归并 SDK/TensorBoard 常见别名，避免同一指标重复成卡。 */
function canonicalMetricName(name: string): string {
  const normalized = String(name || '').trim().toLowerCase().replaceAll('_', '/')
  const aliases: Record<string, string> = {
    'train/accuracy': 'accuracy',
    accuracy: 'accuracy',
    'train/loss': 'loss',
    loss: 'loss',
    'gpu/utilization': 'gpu/utilization',
    'gpu/memory/used/mb': 'gpu/memory-used-mb',
    'gpu/memory/used': 'gpu/memory-used-mb',
  }
  return aliases[normalized] || normalized
}

/** TensorBoard 命名优先于兼容别名。 */
function metricSourcePriority(name: string): number {
  return String(name || '').includes('/') ? 2 : 1
}

/** 返回差异字段业务名称。 */
function diffFieldLabel(field: string): string {
  if (field.startsWith('param.')) {
    const key = field.slice('param.'.length)
    return t('training_core.experimentDetail.analysis.diffLabels.paramField', '参数 · {key}', { key })
  }
  const labels: Record<string, string> = {
    entrypoint: t('training_core.experimentDetail.analysis.diffLabels.entrypoint', '入口命令'),
    args: t('training_core.experimentDetail.analysis.diffLabels.args', '启动参数'),
    gpu_request: t('training_core.experimentDetail.analysis.diffLabels.gpuRequest', 'GPU 请求'),
    env_preset_version_id: t('training_core.experimentDetail.analysis.diffLabels.envVersion', '环境版本'),
    dataset_version_ids: t('training_core.experimentDetail.analysis.diffLabels.datasets', '数据集版本'),
    git_commit_sha: t('training_core.experimentDetail.analysis.diffLabels.commit', '代码提交'),
    image_digest: t('training_core.experimentDetail.analysis.diffLabels.image', '镜像摘要'),
    runner_kind: t('training_core.experimentDetail.analysis.diffLabels.runner', 'Runner'),
    max_runtime_seconds: t('training_core.experimentDetail.analysis.diffLabels.runtime', '最大运行时长'),
  }
  return labels[field] || t('training_core.experimentDetail.analysis.diffLabels.unknown', '其他配置项')
}

/** 返回完整差异值，用于 title 提示。 */
function fullDiffValue(field: string, value: unknown): string {
  if (value === null || value === undefined || value === '') return emptyText
  if (field.startsWith('param.')) return String(value)
  if (field === 'git_commit_sha') return t('training_core.experimentDetail.analysis.diffLabels.commitConfigured', '已记录提交')
  if (field === 'env_preset_version_id') return t('training_core.experimentDetail.analysis.diffLabels.envVersionConfigured', '已配置环境版本')
  if (field === 'dataset_version_ids') {
    const count = Array.isArray(value) ? value.length : value ? 1 : 0
    return count
      ? t('training_core.experimentDetail.analysis.diffLabels.datasetsConfigured', '已配置 {count} 个数据集版本', { count })
      : t('training_core.experimentDetail.analysis.diffLabels.notConfigured', '未配置')
  }
  if (field === 'entrypoint' && typeof value === 'string') return value
  if (field === 'args') {
    if (Array.isArray(value)) return value.length ? value.map(item => String(item)).join(' ') : emptyText
    return t('training_core.experimentDetail.analysis.diffLabels.argsConfigured', '已配置启动参数')
  }
  if (field === 'gpu_request') return t('training_core.experimentDetail.analysis.diffLabels.gpuRequestConfigured', '已配置 GPU 约束')
  if (field === 'image_digest') return t('training_core.experimentDetail.analysis.diffLabels.imageConfigured', '已配置运行镜像')
  if (field === 'runner_kind') return runnerKindLabel(value)
  return typeof value === 'object' ? t('training_core.experimentDetail.analysis.diffLabels.configured', '已配置') : String(value)
}

/** 对内部标识做短展示，并保留完整值到悬浮提示。 */
function formatDiffValue(field: string, value: unknown): string {
  if (value === null || value === undefined || value === '') return emptyText
  if (field.startsWith('param.')) return shortInternalValue(String(value))
  if (field === 'git_commit_sha') return t('training_core.experimentDetail.analysis.diffLabels.commitConfigured', '已记录提交')
  if (field === 'env_preset_version_id') return t('training_core.experimentDetail.analysis.diffLabels.envVersionConfigured', '已配置环境版本')
  if (field === 'dataset_version_ids') {
    const count = Array.isArray(value) ? value.length : value ? 1 : 0
    return count
      ? t('training_core.experimentDetail.analysis.diffLabels.datasetsConfigured', '已配置 {count} 个数据集版本', { count })
      : t('training_core.experimentDetail.analysis.diffLabels.notConfigured', '未配置')
  }
  if (field === 'args') {
    if (Array.isArray(value)) return value.length ? shortInternalValue(value.map(item => String(item)).join(' ')) : emptyText
    return t('training_core.experimentDetail.analysis.diffLabels.argsConfigured', '已配置启动参数')
  }
  if (field === 'gpu_request') return t('training_core.experimentDetail.analysis.diffLabels.gpuRequestConfigured', '已配置 GPU 约束')
  if (field === 'image_digest') return t('training_core.experimentDetail.analysis.diffLabels.imageConfigured', '已配置运行镜像')
  if (field === 'runner_kind') return runnerKindLabel(value)
  if (field === 'max_runtime_seconds') {
    const seconds = Number(value)
    if (seconds === 0) return t('training_core.jobSubmit.runtime.unlimited', '不限')
    if (seconds % 86400 === 0) return t('training_core.jobSubmit.runtime.dayCount', '{count} 天', { count: seconds / 86400 })
    return t('training_core.jobSubmit.runtime.hourCount', '{count} 小时', { count: Math.round(seconds / 3600) })
  }
  if (Array.isArray(value)) return value.length ? value.map(item => shortInternalValue(String(item))).join(', ') : emptyText
  if (typeof value === 'object') return t('training_core.experimentDetail.analysis.diffLabels.configured', '已配置')
  return shortInternalValue(String(value))
}

function runnerKindLabel(value: unknown): string {
  const key = String(value || '').trim()
  const labels: Record<string, string> = {
    docker: t('training_core.experimentDetail.analysis.diffLabels.runnerDocker', 'Docker'),
    venv: t('training_core.experimentDetail.analysis.diffLabels.runnerVenv', 'Python venv'),
  }
  return labels[key] || t('training_core.experimentDetail.analysis.diffLabels.runnerUnknown', '运行器')
}

function shortInternalValue(value: string): string {
  const text = value.trim()
  return text.length > 28 ? `${text.slice(0, 12)}…${text.slice(-8)}` : text
}

function checkpointMetric(checkpoint?: RecommendedCheckpoint | null): string {
  if (!checkpoint?.metric_name) return emptyText
  return checkpoint.metric_value === null || checkpoint.metric_value === undefined
    ? checkpoint.metric_name
    : `${checkpoint.metric_name} = ${checkpoint.metric_value}`
}

function shortObjectKey(value?: string | null): string {
  const parts = String(value || '').split('/').filter(Boolean)
  return parts.at(-1) || emptyText
}

function checkpointObjectLabel(checkpoint?: RecommendedCheckpoint | null): string {
  if (!checkpoint) return emptyText
  const logical = String(checkpoint.logical_path || '').trim()
  if (logical) return logical
  const name = String(checkpoint.name || '').trim()
  if (name) return name
  return shortObjectKey(checkpoint.object_key)
}

function checkpointObjectTitle(checkpoint?: RecommendedCheckpoint | null): string {
  if (!checkpoint) return ''
  const parts = [
    String(checkpoint.logical_path || '').trim(),
    String(checkpoint.name || '').trim(),
    String(checkpoint.object_key || '').trim(),
  ].filter(Boolean)
  return Array.from(new Set(parts)).join(' · ')
}

/** 将分析异常代码转换为用户可读标签。 */
function anomalyLabel(type: string): string {
  const labels: Record<string, string> = {
    no_metrics: t('training_core.experimentDetail.analysis.anomalyTypes.noMetrics', '无指标数据'),
    failed_job: t('training_core.experimentDetail.analysis.anomalyTypes.failedJob', '任务失败'),
    missing_checkpoint: t('training_core.experimentDetail.analysis.anomalyTypes.missingCheckpoint', '无 Checkpoint'),
  }
  return labels[type] || t('training_core.experimentDetail.analysis.anomalyTypes.unknown', '其他异常')
}

/** 返回异常标记的完整悬停说明。 */
function anomalyDescription(item: ExperimentAnomaly): string {
  const descriptions: Record<string, string> = {
    no_metrics: t('training_core.experimentDetail.analysis.anomalyDescriptions.noMetrics', '任务没有可用于对比的指标采样，可能尚未上报或训练提前结束。'),
    failed_job: t('training_core.experimentDetail.analysis.anomalyDescriptions.failedJob', '任务以失败状态结束，打开任务详情可查看退出原因、日志和诊断。'),
    missing_checkpoint: t('training_core.experimentDetail.analysis.anomalyDescriptions.missingCheckpoint', '任务尚未登记可恢复的 Checkpoint。'),
  }
  const description = descriptions[item.type] || t('training_core.experimentDetail.analysis.anomalyDescriptions.unknown', '打开任务详情查看该异常的上下文。')
  return `${description} (${jobLabelById(item.job_id)})`
}

/** 选择或取消选择一个待比较任务。 */
function toggleJobSelection(jobId: string): void {
  if (!canReadJobs.value || loading.value || !jobs.value.some(job => job.id === jobId)) return
  if (selectedJobIds.value.includes(jobId)) {
    selectedJobIds.value = selectedJobIds.value.filter(item => item !== jobId)
  } else if (selectedJobIds.value.length < maxCompareJobs.value) {
    selectedJobIds.value = [...selectedJobIds.value, jobId]
  }
}

const analysisJobSearch = ref('')
const sortedAnalysisJobs = computed(() => [...jobs.value].sort((left, right) => jobTimestamp(right) - jobTimestamp(left)))
const filteredAnalysisJobs = computed(() => {
  const keyword = analysisJobSearch.value.trim().toLowerCase()
  if (!keyword) return sortedAnalysisJobs.value
  return sortedAnalysisJobs.value.filter(job => {
    const label = `${jobDisplayName(job)} ${job.state} ${statePresentation(job.state).label}`.toLowerCase()
    return label.includes(keyword)
  })
})

function selectRecentJobsForAnalysis(): void {
  if (!canReadJobs.value || loading.value || jobs.value.length === 0) return
  const preferred = sortedAnalysisJobs.value.filter(
    job => completedJobStates.has(String(job.state || '').toLowerCase()) || activeJobStates.has(String(job.state || '').toLowerCase()),
  )
  const source = preferred.length > 0 ? preferred : sortedAnalysisJobs.value
  selectedJobIds.value = source.slice(0, Math.min(4, maxCompareJobs.value)).map(job => job.id)
  void loadAnalysis()
}

function clearAnalysisSelection(): void {
  selectedJobIds.value = []
}

function goCompareSelectedJobs(): void {
  if (!canReadTracking.value || selectedJobIds.value.length === 0) return
  activeTab.value = 'tracking'
  if (!analysis.value && !analysisLoading.value) void loadAnalysis()
}


function jobDiagnosis(item: TrainingJobListItem): JobDiagnosisSummary { return parseJobDiagnosis(item) }
function diagnosisHint(item: TrainingJobListItem): string {
  const diagnosis = jobDiagnosis(item)
  return diagnosis.count > 1 ? t('training_core.experimentDetail.overview.diagnosisAvailableCount', '诊断可用 · {count} 项', { count: diagnosis.count })
    : t('training_core.experimentDetail.overview.diagnosisAvailable', '诊断可用')
}
function goJobDiagnosis(jobId: string): void {
  const target = jobs.value.find(item => sameUuid(item.id, jobId))
  if (!loading.value && canReadJobs.value && target && jobDiagnosis(target).available) {
    void router.push({ path: `/plugins/training-core/jobs/${target.id}`, query: { tab: 'timeline' } })
  }
}

function goJob(jobId: string): void {
  if (!loading.value && canReadJobs.value && jobs.value.some(job => sameUuid(job.id, jobId))) router.push(`/plugins/training-core/jobs/${jobId}`)
}

function goJobCheckpoint(jobId: string): void {
  if (!loading.value && canReadJobs.value && jobs.value.some(job => sameUuid(job.id, jobId))) router.push({ path: `/plugins/training-core/jobs/${jobId}`, query: { tab: 'checkpoints' } })
}

/** 转到该实验的真实 Run 追踪页，不在详情页伪造 Run 数据。 */
function goRunTracking(): void {
  const id = expId.value
  if (id) router.push(`/plugins/training-core/experiments/${id}/runs`)
}

/** 转到所属项目的真实报告页；报告筛选仍由报告页面的现有契约负责。 */
function goReports(): void {
  const projectId = exp.value?.project_id
  if (projectId) {
    router.push({
      path: `/plugins/training-core/projects/${projectId}/reports`,
      query: { experiment_id: expId.value },
    })
  }
}



/** 跳转到任务提交页。 */
function goSubmit(): void {
  if (!canSubmitJob.value || loading.value || loadError.value || !exp.value) return
  const id = expId.value
  if (!id) return
  router.push(`/plugins/training-core/experiments/${id}/jobs/submit`)
}

const deleting = ref(false)
let deleteApprovalToken = ''

function deleteStateLabel(state: string | null | undefined): string {
  const labels: Record<string, { key: string; fallback: string }> = {
    pending: { key: 'submitted', fallback: '已提交' },
    submitted: { key: 'submitted', fallback: '已提交' },
    pending_approval: { key: 'pendingApproval', fallback: '等待审批' },
    pending_approval_unavailable: { key: 'approvalUnavailable', fallback: '审批暂不可用' },
    approved: { key: 'approved', fallback: '审批已通过' },
    denied: { key: 'denied', fallback: '审批已拒绝' },
    deleted: { key: 'deleted', fallback: '已删除' },
  }
  const entry = labels[String(state || '')]
  return entry
    ? t(`training_core.projectDelete.states.${entry.key}`, entry.fallback)
    : t('training_core.projectDelete.states.submitted', '已提交')
}

/** 发起实验删除流程，真实删除/审批状态由后端返回。 */
async function onDelete(): Promise<void> {
  if (!canWriteExperiment.value || deleting.value || loading.value) return
  const id = expId.value
  if (!id || !exp.value) return
  const scope = scopeGeneration, name = exp.value.name
  const current = () => !destroyed && scope === scopeGeneration && id === expId.value
  deleting.value = true
  try {
    if (!await confirm(
      t('training_core.common.confirmAction', '确认操作'),
      t('training_core.experimentDetail.confirm.delete', '确定删除实验 "{name}"？此操作不可恢复。', { name }),
    )) return
    if (!current() || !canWriteExperiment.value || loading.value || !exp.value || !sameUuid(exp.value.id, id)) return
    const payload = deleteApprovalToken ? { approval_token: deleteApprovalToken } : undefined
    const resp = await apiCall<DeleteExperimentResponse>(
      c => c.post<DeleteExperimentResponse>(trainingEndpoints.experiments.delete(id), payload),
      { silent: true },
    )
    if (!current()) return
    if (resp?.state === 'expired' && resp.approval_id) {
      deleteApprovalToken = `retry-delete-experiment:${resp.approval_id}`
      showError(t('training_core.projectDelete.result.expiredDescription', '确认已失效，请重新提交删除申请。'))
      return
    }
    if (!resp?.deleted) {
      if (resp?.state === 'pending_approval') showInfo(deleteStateLabel(resp.state))
      else showError(resp?.state ? deleteStateLabel(resp.state) : t('training_core.common.errors.unknown', '未知错误'))
      return
    }
    showSuccess(t('training_core.experimentDetail.messages.deleted', '实验已删除'))
    void goBack({ forceFallback: true, replace: true })
  } catch (err: unknown) {
    if (current()) showError(errorMessage(err))
  } finally {
    deleting.value = false
  }
}

/** 从未知异常中提取错误文本。 */
function errorMessage(err: unknown): string {
  const status = trainingApiErrorStatus(err)
  if (status === 403) return t('training_core.experimentDetail.errors.forbidden', '当前账号无权访问此实验')
  if (status === 404) return t('training_core.experimentDetail.errors.notFound', '实验不存在或已被删除')
  if (status !== null && status >= 500) return t('training_core.experimentDetail.errors.serviceUnavailable', '训练服务暂时不可用，请稍后重试')
  return t('training_core.experimentDetail.errors.actionFailed', '操作失败，请稍后重试')
}


const reportsPanel = ref<{ refresh: () => Promise<void> } | null>(null)
const reportsDirty = ref(false)
const experimentStreamTarget = computed(() => {
  const id = expId.value
  if (!id) return null
  const standard = standardUuid(id)
  return {
    ticketUrl: trainingEndpoints.experiments.telemetryStreamTicket(id),
    expectedStreamId: `experiments/${standard}/telemetry`,
    eventType: 'training.experiment.updated',
    validateData: (data: Record<string, unknown>) =>
      typeof data.experiment_id === 'string' && sameUuid(data.experiment_id, id),
  }
})
useTrainingRealtimeStream<'jobs' | 'runs' | 'reports' | 'experiment'>({
  target: experimentStreamTarget,
  active: computed(() => Boolean(exp.value) && !loadError.value),
  kinds: ['jobs', 'runs', 'reports', 'experiment'],
  onUpdate: (kind) => {
    if (kind === 'runs' && activeTab.value === 'tracking' && selectedJobIds.value.length > 0) {
      void loadAnalysis()
      return
    }
    if (kind === 'reports') {
      if (activeTab.value === 'reports') {
        reportsDirty.value = false
        void reportsPanel.value?.refresh()
      } else {
        reportsDirty.value = true
      }
      return
    }
    void load(true)
  },
  onCatchup: () => {
    void load(true)
    if (activeTab.value === 'reports') {
      reportsDirty.value = false
      void reportsPanel.value?.refresh()
    } else {
      reportsDirty.value = true
    }
  },
})

function restoreTab(): void {
  activeTab.value = parseExperimentTab(route.query.tab, { jobs: canReadJobs.value, tracking: canReadTracking.value, reports: canReadReports.value })
}
onMounted(() => { restoreTab(); void load() })
watch(() => route.query.tab, restoreTab)
watch(activeTab, tab => {
  const expected = tab === 'overview' ? undefined : tab
  if (route.query.tab !== expected) void router.replace({ query: { ...route.query, tab: expected } })
  if (tab === 'reports' && reportsDirty.value) {
    reportsDirty.value = false
    void reportsPanel.value?.refresh()
  }
})
watch([canReadJobs, canReadTracking, canReadReports], restoreTab)
watch(expId, () => {
  scopeGeneration++
  deleteApprovalToken = ''
  selectedJobIds.value = []; metricFilter.value = ''; analysisJobSearch.value = ''; restoreTab()
  archiveDialog.value = false
  void load()
}, { flush: 'sync' })
onUnmounted(() => { destroyed = true; scopeGeneration++ })
</script>

<style scoped>
.training-experiment-detail {
  max-width: var(--sm-page-max-width, 1600px);
  margin: 0 auto;
  padding: 0;
}

.training-experiment-detail__breadcrumbs {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  margin-bottom: 14px;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 0.8125rem;
}
.training-experiment-detail__breadcrumbs > span:not(.training-experiment-detail__breadcrumb-current) { flex-shrink: 0; white-space: nowrap; }
.training-experiment-detail__breadcrumbs :deep(.v-icon) { flex-shrink: 0; }

.training-experiment-detail :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-experiment-detail__breadcrumb-link {
  min-width: 0;
  flex-shrink: 0;
  white-space: nowrap;
  padding: 2px 5px;
  border: 0;
  border-radius: 5px;
  color: rgba(var(--v-theme-on-surface), 0.64);
  background: transparent;
  cursor: pointer;
  font: inherit;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-experiment-detail__breadcrumb-link:hover,
.training-experiment-detail__breadcrumb-link:focus-visible {
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-on-surface), 0.06);
  outline: none;
}

.training-experiment-detail__breadcrumb-link--project,
.training-experiment-detail__breadcrumb-current {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-experiment-detail__breadcrumb-link--project {
  flex-shrink: 1;
  max-width: 220px;
}

.training-experiment-detail__breadcrumb-current {
  color: rgba(var(--v-theme-on-surface), 0.88);
  font-weight: 550;
}

.training-experiment-detail__tabs {
  --v-tabs-height: 40px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
}

.training-experiment-detail__tabs :deep(.v-tab) {
  min-width: 0;
  height: 40px !important;
  min-height: 40px !important;
  padding-inline: 14px;
  border-radius: 0 !important;
  border-bottom: 2px solid transparent;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: 13.5px;
  font-weight: 500;
  letter-spacing: 0;
  text-transform: none;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-experiment-detail__tabs :deep(.v-tab:not(.v-tab--selected):hover) {
  color: rgba(var(--v-theme-on-surface), 0.94);
  background: rgba(var(--v-theme-on-surface), 0.04);
}

.training-experiment-detail__tabs :deep(.v-tab--selected) {
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
  border-bottom-color: rgb(var(--v-theme-primary));
}

.training-experiment-detail__tabs :deep(.v-tab--selected .v-btn__overlay) {
  opacity: 0;
}

.training-experiment-detail__tab-count {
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

.training-experiment-detail__tabs :deep(.v-tab--selected) .training-experiment-detail__tab-count {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.training-experiment-detail__overview {
  display: flex;
  flex-direction: column;
  gap: 16px;
  margin-top: 16px;
}

.training-experiment-detail__metrics-card {
  border-radius: var(--sm-radius, 8px);
}

.training-experiment-detail__metrics-body {
  padding: 14px 20px !important;
}

.training-experiment-detail__metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

.training-experiment-detail__metric {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  padding: 2px 20px;
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.22));
}

.training-experiment-detail__metric:first-child {
  padding-inline-start: 0;
}

.training-experiment-detail__metric:last-child {
  border-right: 0;
  padding-inline-end: 0;
}

.training-experiment-detail__metric-copy {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.training-experiment-detail__metric-label {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  line-height: 1.3;
}

.training-experiment-detail__metric-value {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 20px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.25;
  color: rgb(var(--v-theme-on-surface));
}

.training-experiment-detail__overview-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 340px);
  gap: 16px;
  align-items: start;
}

.training-experiment-detail__overview-grid--single {
  grid-template-columns: minmax(0, 1fr);
}

.training-experiment-detail__panel {
  border-radius: var(--sm-radius, 8px);
  overflow: hidden;
}

.training-experiment-detail__panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 46px;
  padding: 8px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 16%, rgb(var(--v-theme-surface)));
}

.training-experiment-detail__panel-header h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  color: rgb(var(--v-theme-on-surface));
}

.training-experiment-detail__panel-body {
  padding: 12px 16px !important;
}

.training-experiment-detail__activity-item {
  padding-inline: 4px !important;
  border-radius: 6px;
}

.training-experiment-detail__activity-title {
  font-size: 13px;
  font-weight: 600;
}

.training-experiment-detail__activity-meta {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
}

@media (max-width: 960px) {
  .training-experiment-detail__metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    row-gap: 14px;
  }

  .training-experiment-detail__metric:nth-child(2n) {
    border-right: 0;
  }

  .training-experiment-detail__metric:nth-child(odd) {
    padding-inline-start: 0;
  }

  .training-experiment-detail__overview-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.training-experiment-detail__overview-empty {
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 10px;
  min-height: 72px;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  flex-wrap: wrap;
}

.training-experiment-detail__overview-empty:has(.state-illustration) {
  flex-direction: column;
}

.training-experiment-detail__recent-card { container: experiment-recent / inline-size; }
.training-experiment-detail__recent-cards { display: none; }
@container experiment-recent (max-width: 800px) {
  .training-experiment-detail__recent-cards { display: block; }
  .training-experiment-detail__overview-table { display: none; }
}

.training-experiment-detail__overview-table :deep(th) {
  white-space: nowrap;
  font-size: 0.72rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 24%, rgb(var(--v-theme-surface)));
}

.training-experiment-detail__overview-table :deep(tbody tr) {
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-experiment-detail__overview-table :deep(tbody tr:hover) {
  background: rgba(var(--v-theme-primary), 0.04);
}

.training-experiment-detail__overview-table :deep(table) {
  width: 100%;
  min-width: 0;
  table-layout: fixed;
}

.training-experiment-detail__overview-table :deep(th),
.training-experiment-detail__overview-table :deep(td) {
  padding-inline: 8px;
  padding-block: 9px;
  font-size: 0.75rem;
  overflow-wrap: anywhere;
  vertical-align: middle;
}

.training-experiment-detail__overview-table :deep(.training-experiment-detail__overview-column-task) {
  width: 13%;
}

/* 环境预设 / 数据集版本按视觉稿单行省略展示（完整值由 title 提供），
   避免长预设/数据集名把任务行撑成多行、破坏 8 行列表的密度。
   宽度交由列宽（table-layout: fixed）决定，不额外限制，列宽足够时展示完整标签。 */
.training-experiment-detail__overview-table :deep(.training-experiment-detail__overview-resource-value) {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-experiment-detail__overview-table :deep(th:nth-child(2)),
.training-experiment-detail__overview-table :deep(td:nth-child(2)) {
  width: 13%;
}

.training-experiment-detail__overview-table :deep(th:nth-child(3)),
.training-experiment-detail__overview-table :deep(td:nth-child(3)) {
  width: 14%;
}

.training-experiment-detail__overview-table :deep(th:nth-child(4)),
.training-experiment-detail__overview-table :deep(td:nth-child(4)) {
  width: 13%;
}

.training-experiment-detail__overview-table :deep(th:nth-child(5)),
.training-experiment-detail__overview-table :deep(td:nth-child(5)) {
  width: 16%;
}

.training-experiment-detail__overview-table :deep(.training-experiment-detail__overview-column-started),
.training-experiment-detail__overview-table :deep(.training-experiment-detail__overview-column-updated) {
  width: 11%;
  overflow-wrap: normal;
  word-break: keep-all;
}

.training-experiment-detail__overview-table :deep(th:last-child),
.training-experiment-detail__overview-table :deep(td:last-child) {
  width: 64px;
}

.training-experiment-detail__job-name {
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-experiment-detail__entrypoint {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-experiment-detail__reports-card {
  min-height: 132px;
}

.training-experiment-detail__jobs-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px 16px;
  margin-bottom: 12px;
}

.training-experiment-detail__jobs-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  flex: 1 1 320px;
  justify-content: flex-end;
}

.training-experiment-detail__job-search {
  flex: 0 1 320px;
  min-width: 200px;
  max-width: 360px;
}

.training-experiment-detail__analysis-controls {
  display: grid;
  grid-template-columns: minmax(220px, 360px) 1fr;
  gap: 12px;
  align-items: center;
  margin-bottom: 12px;
}

.training-experiment-detail__picker {
  padding: 12px 14px;
  border: 1px solid rgba(var(--v-border-color), 0.22);
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.02);
}

.training-experiment-detail__picker--empty {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.training-experiment-detail__picker-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  margin-bottom: 10px;
}

.training-experiment-detail__picker-search {
  width: 210px;
}

.training-experiment-detail__picker-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 8px;
  max-height: 210px;
  overflow-y: auto;
}

.training-experiment-detail__picker-item {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 8px 10px;
  border: 1px solid rgba(var(--v-border-color), 0.22);
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.8125rem;
  text-align: start;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-experiment-detail__picker-item:hover:not(:disabled) {
  border-color: rgba(var(--v-theme-primary), 0.55);
  background: rgba(var(--v-theme-primary), 0.04);
}

.training-experiment-detail__picker-item--selected {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.08);
}

.training-experiment-detail__picker-item:disabled {
  opacity: 0.48;
  cursor: not-allowed;
}

.training-experiment-detail__picker-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.training-experiment-detail__picker-time {
  font-size: 0.7rem;
  color: rgba(var(--v-theme-on-surface), 0.58);
  white-space: nowrap;
}

.training-experiment-detail__analysis-empty {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 16px;
}

.training-experiment-detail__analysis-grid {
  display: grid;
  grid-template-columns: minmax(280px, 1fr) minmax(220px, 0.8fr);
  gap: 16px;
}

.training-experiment-detail__ranking-list {
  display: grid;
  gap: 6px;
}

.training-experiment-detail__ranking-item {
  display: grid;
  grid-template-columns: minmax(150px, 1fr) minmax(112px, auto) minmax(80px, auto);
  gap: 12px;
  align-items: center;
  min-height: 44px;
  padding: 8px 10px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}

.training-experiment-detail__ranking-name {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 8px;
}

.training-experiment-detail__ranking-name strong {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-experiment-detail__job-link {
  justify-self: start;
  padding: 0;
  border: 0;
  color: rgb(var(--v-theme-primary));
  background: transparent;
  cursor: pointer;
}

.training-experiment-detail__ranking-value {
  justify-self: end;
  font-variant-numeric: tabular-nums;
}

.training-experiment-detail__metric-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
}

.training-experiment-detail__diff-table {
  overflow-x: auto;
}

.training-experiment-detail__diff-table td {
  min-width: 150px;
  max-width: 320px;
  white-space: normal;
  overflow-wrap: anywhere;
}

.training-experiment-detail__object-key {
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-experiment-detail__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 56px 20px;
  text-align: center;
}

code {
  background: rgba(var(--v-theme-surface-variant), 0.4);
  padding: 2px 6px;
  border-radius: 4px;
  font-family: 'JetBrains Mono', 'Menlo', monospace;
}

@media (max-width: 600px) {







  .training-experiment-detail__breadcrumbs {
    margin-bottom: 10px;
    font-size: 0.75rem;
  }

  .training-experiment-detail__breadcrumb-link--project {
    max-width: 35vw;
  }




  .training-experiment-detail__tabs :deep(.v-slide-group__content) {
    width: 100%;
    justify-content: space-between;
  }

  .training-experiment-detail__tabs :deep(.v-tab) {
    flex: 1 1 0;
    min-width: 0 !important;
    padding-inline: 4px;
    font-size: 0.875rem;
    white-space: nowrap;
  }

  .training-experiment-detail__metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .training-experiment-detail__metric {
    padding: 10px 8px;
    border-right: 0;
    border-bottom: 1px solid rgba(var(--v-border-color), 0.52);
  }

  .training-experiment-detail__metric:nth-last-child(-n + 2) {
    border-bottom: 0;
  }

  .training-experiment-detail__metric:first-child {
    padding-inline-start: 8px;
  }

  .training-experiment-detail__overview-empty {
    align-items: flex-start;
    flex-direction: column;
    padding-block: 8px;
  }

  .training-experiment-detail__analysis-controls,
  .training-experiment-detail__analysis-grid {
    grid-template-columns: 1fr;
  }

  .training-experiment-detail__jobs-header {
    align-items: stretch;
    flex-direction: column;
  }

  .training-experiment-detail__jobs-actions {
    flex: 0 0 auto;
    width: 100%;
    justify-content: stretch;
  }

  .training-experiment-detail__job-search,
  .training-experiment-detail__picker-search {
    flex: 1 1 100%;
    width: 100%;
    max-width: none;
  }

  .training-experiment-detail__picker-grid {
    grid-template-columns: 1fr;
  }

  .training-experiment-detail__ranking-item {
    grid-template-columns: minmax(0, 1fr) auto;
  }

  .training-experiment-detail__ranking-value {
    grid-column: 2;
    grid-row: 1;
  }
}

@media (max-width: 1100px) {
  .training-experiment-detail__analysis-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 959px) {
  .training-experiment-detail__metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .training-experiment-detail__metric:nth-child(2) {
    border-right: 0;
  }

  .training-experiment-detail__metric:nth-child(-n + 2) {
    border-bottom: 1px solid rgba(var(--v-border-color), 0.52);
  }
}



/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
 .training-experiment-detail__diagnosis-hint { display: block; text-align: start; text-decoration: underline; text-underline-offset: 2px; margin-top: 4px; }
</style>
