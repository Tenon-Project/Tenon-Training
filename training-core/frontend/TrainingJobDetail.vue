<template>
  <v-container fluid class="training-job-detail">
    <div v-if="pageLoading && !job" class="pa-2" role="status">
      <v-skeleton-loader type="heading, divider, article, table-row@3" />
    </div>
    <v-alert
      v-else-if="pageError"
      type="warning"
      variant="tonal"
      prominent
      :title="t('training_core.jobDetail.loadErrorTitle', '无法查看训练任务')"
      :text="pageError"
    >
      <template #append>
        <v-btn
          v-if="pageErrorRetryable"
          variant="tonal"
          color="primary"
          :loading="pageRetrying"
          @click="retryPage"
        >
          {{ t('training_core.jobDetail.actions.retryPage', '重试') }}
        </v-btn>
        <v-btn variant="text" @click="goBack()">
          {{ t('training_core.common.actions.back', '返回') }}
        </v-btn>
      </template>
    </v-alert>
    <template v-else-if="job">
    <nav class="training-job-detail__breadcrumbs" :aria-label="t('training_core.jobDetail.breadcrumbLabel', '训练任务路径')">
      <button
        type="button"
        class="training-job-detail__crumb-link"
        @click="navigateToCrumb('/plugins/training-core/projects')"
      >{{ t('training_core.jobDetail.breadcrumbs.training', '训练项目') }}</button>
      <v-icon icon="mdi-chevron-right" size="15" class="training-job-detail__crumb-sep" aria-hidden="true" />
      <button
        v-if="job.project_id"
        type="button"
        class="training-job-detail__crumb-link"
        @click="navigateToCrumb(`/plugins/training-core/projects/${job.project_id}`)"
      >{{ projectName || t('training_core.jobDetail.breadcrumbs.projectFallback', '项目') }}</button>
      <span v-else class="training-job-detail__crumb-text">{{ projectName || t('training_core.jobDetail.breadcrumbs.projectFallback', '项目') }}</span>
      <v-icon icon="mdi-chevron-right" size="15" class="training-job-detail__crumb-sep" aria-hidden="true" />
      <button
        v-if="job.experiment_id"
        type="button"
        class="training-job-detail__crumb-link"
        @click="navigateToCrumb(`/plugins/training-core/experiments/${job.experiment_id}`)"
      >{{ experimentName || t('training_core.jobDetail.breadcrumbs.experimentFallback', '实验') }}</button>
      <span v-else class="training-job-detail__crumb-text">{{ experimentName || t('training_core.jobDetail.breadcrumbs.experimentFallback', '实验') }}</span>
      <v-icon icon="mdi-chevron-right" size="15" class="training-job-detail__crumb-sep" aria-hidden="true" />
      <span class="training-job-detail__crumb-current">{{ t('training_core.jobDetail.breadcrumbs.detail', '任务详情') }}</span>
    </nav>

    <JobDetailHeader :job-id="jobId" :name="jobDisplayName" :state="visibleExecutionPhase" :archived="Boolean(job.archived_at)"
      :submitted-at="formatTime(job.submitted_at)" :duration="runDurationText"
      :can-stop="canStop" :can-retry="canRetry" :can-clone="canSubmitJob"
      :can-archive="canArchive" :can-delete="canDeleteTask" :delete-block-reason="deleteBlockReason" :deleting="deletingTask"
      :stopping="cancelling" :retrying="retrying" :archiving="archiving" :cloning="cloning"
      @back="goBack()" @stop="requestStop" @retry="onRetry" @clone="openCloneDialog" @archive="requestArchive" @delete="requestDeleteTask" />

    <section class="training-job-detail__lifecycle mb-4">
      <JobLifecycleRail
        :state="visibleExecutionPhase"
        :steps="timelineSteps"
        :label="t('training_core.jobDetail.lifecycleLabel', '任务生命周期')"
      />
    </section>

    <v-tabs v-model="activeTab" color="primary" align-tabs="start" hide-slider density="compact" show-arrows class="training-job-detail__tabs">
      <v-tab :rounded="0" :ripple="false" value="overview"><v-icon start size="17">mdi-view-dashboard-outline</v-icon>{{ t('training_core.jobDetail.tabs.overview', '概览') }}</v-tab>
      <v-tab :rounded="0" :ripple="false" value="logs"><v-icon start size="17">mdi-console-line</v-icon>{{ t('training_core.jobDetail.tabs.logs', '日志') }}</v-tab>
      <v-tab :rounded="0" :ripple="false" data-help-id="training.job.resources" value="resources"><v-icon start size="17">mdi-chart-areaspline</v-icon>{{ t('training_core.jobDetail.tabs.resources', '资源') }}</v-tab>
      <v-tab v-if="canReadTracking" :rounded="0" :ripple="false" value="metrics"><v-icon start size="17">mdi-chart-line</v-icon>{{ t('training_core.jobDetail.tabs.metrics', '训练曲线') }}</v-tab>
      <v-tab :rounded="0" :ripple="false" data-help-id="training.job.diagnostics" value="timeline">
        <v-icon start size="17">mdi-timeline-clock-outline</v-icon>
        {{ t('training_core.jobDetail.tabs.timeline', '诊断') }}
      </v-tab>
      <v-tab v-if="canReadArtifacts" :rounded="0" :ripple="false" value="artifacts">
        <v-icon start size="17">mdi-package-variant-closed</v-icon>
        {{ t('training_core.jobDetail.tabs.artifacts', '产出物') }}
      </v-tab>
      <v-tab v-if="canReadArtifacts" :rounded="0" :ripple="false" value="checkpoints">
        <v-icon start size="17">mdi-map-marker-check-outline</v-icon>
        {{ t('training_core.jobDetail.tabs.checkpoints', 'Checkpoint') }}
      </v-tab>
      <v-tab v-if="canReadModels" :rounded="0" :ripple="false" value="models">
        <v-icon start size="17">mdi-cube-outline</v-icon>
        {{ t('training_core.jobDetail.tabs.models', '模型') }}
      </v-tab>
    </v-tabs>
    <v-window v-model="activeTab" :touch="false" class="mt-3">
      <v-window-item value="overview" :transition="false" :reverse-transition="false">
        <div class="training-job-detail__overview-grid">
          <div class="training-job-detail__overview-main">
            <v-alert
              v-if="showJobFailureSummary"
              type="error"
              variant="tonal"
              density="comfortable"
              rounded="lg"
              class="mb-3"
              data-test="job-failure-summary"
            >
              <template #title>
                <div class="d-flex align-center flex-wrap ga-2">
                  <span>{{ failureTypeLabel }}</span>
                </div>
              </template>
              <div class="text-body-2" data-test="job-failure-summary-text">{{ failureSummaryText }}</div>
              <details v-if="failureDetailsText" class="training-job-detail__failure-details" data-test="job-failure-details">
                <summary>
                  <span class="training-job-detail__failure-expand">{{ t('training_core.jobDetail.failure.expand', '查看完整错误') }}</span>
                  <span class="training-job-detail__failure-collapse">{{ t('training_core.jobDetail.failure.collapse', '收起错误详情') }}</span>
                </summary>
                <pre>{{ failureDetailsText }}</pre>
              </details>
            </v-alert>
            <v-alert v-if="job?.artifact_collection_paused && canReadArtifacts" type="warning" variant="tonal" density="compact" rounded="lg" class="mb-3" data-test="job-artifact-publication-paused">
              {{ t(artifactPauseReasonKey) }}
              <template #append>
                <v-btn v-if="job?.artifact_collection_recoverable && canWriteArtifacts" size="small" variant="text" :loading="artifactRecoveryBusy" :disabled="artifactDiscardBusy" @click="resumeArtifactPublication">{{ t('training_core.artifactDelivery.recheckPublication') }}</v-btn>
                <v-btn v-if="hasPermission('plugin.training-core.job.delete')" size="small" color="error" variant="text" :loading="artifactDiscardBusy" :disabled="artifactRecoveryBusy" @click="discardArtifactPublication">{{ t('training_core.artifactDelivery.discardUnpublished') }}</v-btn>
              </template>
            </v-alert>
            <v-alert v-else-if="failedRequiredOutputs.length" type="error" variant="tonal" density="compact" rounded="lg" class="mb-3" data-test="job-required-artifact-failure">
              <template #title>{{ t('training_core.artifactDelivery.requiredFailed', '必需产物收集失败，请核对输出目录') }}</template>
              <ul class="ps-4">
                <li v-for="output in failedRequiredOutputs" :key="output.name"><code class="training-job-detail__path-code">{{ output.path }}</code> · {{ t(`training_core.artifactDelivery.status.${output.status}`) }}<div v-if="output.detail" class="text-caption">{{ output.detail }}</div></li>
              </ul>
              <template #append><v-btn variant="text" size="small" @click="activeTab = 'logs'">{{ t('training_core.jobDetail.actions.viewLogs', '查看日志') }}</v-btn></template>
            </v-alert>
            <v-card variant="outlined" class="training-job-detail__surface-card">
              <v-card-title class="training-job-detail__card-heading">
                <span class="training-job-detail__card-heading-title">
                  <v-icon icon="mdi-tune-variant" size="18" class="training-job-detail__card-heading-icon" />
                  <span>{{ t('training_core.jobDetail.cards.configuration', '配置信息') }}</span>
                </span>
                <v-chip v-if="job.lineage_kind && job.lineage_kind !== 'original'" size="small" variant="tonal" color="primary">{{ lineageText }}</v-chip>
              </v-card-title>
              <v-divider />
              <v-card-text class="pa-0">
                <dl class="training-job-detail__config-list">
                  <div class="training-job-detail__config-row">
                    <dt><v-icon icon="mdi-package-variant-closed" size="18" />{{ t('training_core.jobDetail.configuration.environment', '环境预设') }}</dt>
                    <dd :class="{ 'training-job-detail__muted': !job.env_preset_version_id }">
                      <button v-if="canOpenEnvironmentPreset" type="button" class="training-job-detail__reference-link"
                        :disabled="environmentNavigationLoading" data-test="job-environment-link" @click="openEnvironmentPreset">
                        {{ configuredRef(job.env_preset_version_id, job.env_preset_version_label, 'environment') }}
                      </button>
                      <span v-else>{{ configuredRef(job.env_preset_version_id, job.env_preset_version_label, 'environment') }}</span>
                    </dd>
                  </div>
                  <div v-if="datasetItems.length" class="training-job-detail__config-row" data-test="job-datasets">
                    <dt><v-icon icon="mdi-database-outline" size="18" />{{ t('training_core.jobDetail.configuration.datasets', '数据集') }}</dt>
                    <dd class="training-job-detail__dataset-list">
                      <template v-for="(item, index) in datasetItems" :key="`${item.versionId}-${index}`">
                        <button
                          v-if="item.clickable"
                          type="button"
                          class="training-job-detail__reference-link"
                          :title="item.tooltip"
                          data-test="job-dataset-link"
                          @click="openDatasetVersion(item)"
                        >{{ item.label }}</button>
                        <span v-else :title="item.tooltip">{{ item.label }}</span>
                      </template>
                    </dd>
                  </div>
                  <div class="training-job-detail__config-row training-job-detail__config-row--command">
                    <dt><v-icon icon="mdi-console-line" size="18" />{{ t('training_core.jobDetail.configuration.entrypoint', '入口命令') }}</dt>
                    <dd>
                      <div v-if="job.entrypoint" class="training-job-detail__command-box">
                        <code class="training-job-detail__command">{{ job.entrypoint }}</code>
                        <v-btn
                          :icon="copiedOverviewKey === 'entrypoint' ? 'mdi-check' : 'mdi-content-copy'"
                          size="x-small"
                          variant="text"
                          :color="copiedOverviewKey === 'entrypoint' ? 'success' : 'default'"
                          rounded="lg"
                          :title="copiedOverviewKey === 'entrypoint' ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制')"
                          :aria-label="copiedOverviewKey === 'entrypoint' ? t('training_core.log.copied', '已复制') : t('training_core.log.copy', '复制')"
                          @click="copyOverviewValue('entrypoint', job.entrypoint)"
                        />
                      </div>
                      <span v-else class="training-job-detail__muted">{{ emptyText }}</span>
                    </dd>
                  </div>
                  <div class="training-job-detail__config-row">
                    <dt><v-icon icon="mdi-variable" size="18" />{{ t('training_core.jobDetail.configuration.environmentVariables', '环境变量') }}</dt>
                    <dd>
                      <ul v-if="environmentEntries.length" class="training-job-detail__env-list">
                        <li v-for="entry in environmentEntries" :key="entry.name">
                          <code>{{ entry.name }}</code><span> = </span>
                          <span v-if="entry.secret" class="training-job-detail__muted">{{ t('training_core.jobDetail.configuration.encryptedVariable', '敏感变量 · 值隐藏') }}</span>
                          <code v-else>{{ entry.value }}</code>
                        </li>
                      </ul>
                      <span v-else class="training-job-detail__muted">{{ emptyText }}</span>
                    </dd>
                  </div>
                  <div class="training-job-detail__config-row">
                    <dt><v-icon icon="mdi-format-list-numbered" size="18" />{{ t('training_core.jobDetail.configuration.priority', '优先级') }}</dt>
                    <dd>{{ formatJobPriority(job.priority, t) }}</dd>
                  </div>
                  <div class="training-job-detail__config-row">
                    <dt><v-icon icon="mdi-expansion-card-variant" size="18" />{{ t('training_core.jobDetail.configuration.gpu', 'GPU') }}</dt>
                    <dd data-test="job-configuration-gpu" :class="{ 'training-job-detail__muted': gpuConfigurationLabel === emptyText }">{{ gpuConfigurationLabel }}</dd>
                  </div>
                  <div class="training-job-detail__config-row">
                    <dt><v-icon icon="mdi-cpu-64-bit" size="18" />{{ t('training_core.jobDetail.configuration.compute', 'CPU / 内存配置') }}</dt>
                    <dd data-test="job-configuration-compute">{{ computeConfigurationLabel }}</dd>
                  </div>
                  <div v-if="job.resume_checkpoint_id" class="training-job-detail__config-row">
                    <dt><v-icon icon="mdi-map-marker-check-outline" size="18" />{{ t('training_core.jobDetail.details.checkpoint', 'Checkpoint') }}</dt>
                    <dd>{{ t('training_core.jobDetail.details.checkpointConfigured', '已配置恢复 Checkpoint') }}</dd>
                  </div>
                </dl>
                <details v-if="job.distributed_network" class="training-job-detail__network-details">
                  <summary class="training-job-detail__network-summary">
                    <span>{{ t('training_core.jobDetail.configuration.networkPreflight', '网络预检') }}</span>
                    <v-chip
                      size="x-small"
                      variant="tonal"
                      :color="job.distributed_network.ready ? 'success' : 'error'"
                    >
                      {{ job.distributed_network.ready
                        ? t('training_core.jobDetail.configuration.networkPassed', '已通过')
                        : t('training_core.jobDetail.configuration.networkFailed', '未通过') }}
                    </v-chip>
                  </summary>
                  <ul v-if="job.distributed_network.links.length" class="training-job-detail__network-links mt-2 ps-5">
                    <li v-for="link in job.distributed_network.links" :key="link.source + ':' + link.target">
                      {{ job.distributed_nodes?.[link.source]?.name || link.source }}
                      →
                      {{ job.distributed_nodes?.[link.target]?.name || link.target }}
                      · <span class="training-job-detail__mono">{{ t('training_core.jobDetail.configuration.networkMeasurement', '{latency} ms · {bandwidth} Mbit/s', {
                        latency: (link.connect_us / 1000).toFixed(2), bandwidth: (link.throughput_kbps / 1000).toFixed(1),
                      }) }}</span>
                    </li>
                  </ul>
                </details>
              </v-card-text>
            </v-card>

          </div>

          <aside class="training-job-detail__overview-side">
            <v-card variant="outlined" class="training-job-detail__surface-card">
              <v-card-title class="training-job-detail__card-heading">
                <span class="training-job-detail__card-heading-title">
                  <v-icon icon="mdi-play-box-outline" size="18" class="training-job-detail__card-heading-icon" />
                  <span>{{ t('training_core.jobDetail.cards.execution') }}</span>
                </span>
              </v-card-title>
              <v-divider />
              <v-card-text>
                <dl class="training-job-detail__side-list">
                  <div><dt>{{ t('training_core.jobDetail.resources.launchMode', '提交方式') }}</dt><dd>{{ submittedViaLabel(job.submitted_via) }}</dd></div>
                  <div v-if="job.submitted_by || job.submitted_by_user_id"><dt>{{ t('training_core.jobDetail.resources.submittedBy', '提交人') }}</dt><dd class="d-flex justify-end"><UserIdentity :user="job?.submitted_by" :user-id="job?.submitted_by_user_id" :size="22" :show-secondary="false" /></dd></div>
                  <div>
                    <dt>{{ t('training_core.jobDetail.resources.nodes', '运行节点') }}</dt>
                    <dd :class="{ 'training-job-detail__muted': assignedNodeSummary === emptyText }">
                      <template v-if="canOpenNodeControl && assignedNodeLinks.length">
                        <template v-for="(node, index) in assignedNodeLinks" :key="node.uuid">
                          <span v-if="index > 0">, </span>
                          <button
                            type="button"
                            class="training-job-detail__reference-link"
                            :title="t('training_core.jobDetail.resources.openNodeControlHint', '点击打开节点管理面板')"
                            data-test="job-overview-node-link"
                            @click="openNodeControl(node.uuid)"
                          >{{ node.name }}</button>
                        </template>
                      </template>
                      <span v-else>{{ assignedNodeSummary }}</span>
                    </dd>
                  </div>
                  <div><dt>{{ t('training_core.jobDetail.resources.startTime', '开始时间') }}</dt><dd :class="['training-job-detail__mono', { 'training-job-detail__muted': !authoritativeStartedAt }]">{{ formatTime(authoritativeStartedAt) }}</dd></div>
                </dl>
                <section v-if="job.estimated_gpu_hours || job.actual_gpu_hours || terminalStates.has(job.state)" class="training-job-detail__usage-card">
                  <h3 class="training-job-detail__usage-title">{{ t('training_core.jobDetail.cards.resources', '资源使用') }}</h3>
                  <div class="training-job-detail__usage">
                    <div class="d-flex justify-space-between text-caption text-medium-emphasis">
                      <span>{{ t('training_core.jobDetail.resources.gpuHours', 'GPU·小时') }}</span>
                      <span class="training-job-detail__mono">{{ formatGpuHours(job.actual_gpu_hours) }} / {{ formatGpuHours(job.estimated_gpu_hours) }}</span>
                    </div>
                    <v-progress-linear
                      :model-value="gpuProgress"
                      :color="gpuProgress > 100 ? 'error' : gpuProgress > 80 ? 'warning' : 'primary'"
                      height="6"
                      rounded
                    />
                  </div>
                  <dl v-if="terminalStates.has(job.state)" class="training-job-detail__side-list training-job-detail__side-list--compact mt-3">
                    <div><dt>{{ t('training_core.jobDetail.resources.exitCode', '退出码') }}</dt><dd class="training-job-detail__mono">{{ exitSummary }}</dd></div>
                  </dl>
                </section>
              </v-card-text>
            </v-card>
          </aside>
        </div>
      </v-window-item>
      <v-window-item value="logs" :transition="false" :reverse-transition="false">
        <LogTail v-if="activeTab === 'logs'" :job-id="job.id" :finished="terminalStates.has(job.state)" />
      </v-window-item>
      <v-window-item value="timeline" :transition="false" :reverse-transition="false">
        <div class="training-job-detail__timeline">
          <v-progress-linear v-if="timelineLoading" indeterminate color="primary" :aria-label="t('training_core.common.loading', '加载中...')" class="mb-3" />
          <v-alert v-if="timelineLoadError" type="warning" variant="tonal" density="compact" class="mb-3">
            {{ t('training_core.jobDetail.timeline.loadFailed') }}
            <template #append><v-btn variant="text" color="warning" :loading="timelineLoading" @click="retryTimeline">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
          </v-alert>
          <v-alert
            v-if="dispatchStalled"
            type="warning"
            variant="tonal"
            density="compact"
            class="mb-3"
            data-help-id="training.job.dispatch-stalled"
          >
            <div class="training-job-detail__dispatch-stall">
              <div>
                <div class="text-subtitle-2">{{ t('training_core.jobDetail.diagnostics.dispatchReset.title', '派发状态不确定') }}</div>
                <div class="text-body-2">
                  {{ t('training_core.jobDetail.diagnostics.dispatchReset.hint', '上一次派发可能已启动执行资源，系统已锁定自动重放。确认节点上没有残留容器或进程后，可在此重置并重新排队。') }}
                </div>
                <div v-if="dispatchResetNotice" class="text-body-2 text-success mt-1">{{ dispatchResetNotice }}</div>
                <div v-if="dispatchResetError" class="text-body-2 text-error mt-1">{{ dispatchResetError }}</div>
              </div>
              <v-btn
                v-if="canAdminScheduler"
                size="small"
                variant="tonal"
                color="warning"
                rounded="lg"
                :loading="dispatchResetBusy"
                :disabled="dispatchResetBusy"
                @click="resetDispatch"
              >{{ t('training_core.jobDetail.diagnostics.dispatchReset.action', '重置派发并重新排队') }}</v-btn>
            </div>
          </v-alert>
          <div class="training-job-detail__obs-bar mb-4">
            <div class="training-job-detail__obs-item">
              <span class="training-job-detail__obs-label">{{ t('training_core.jobDetail.timeline.runner', '执行器类型') }}</span>
              <span class="training-job-detail__obs-value" data-test="job-diagnostics-runner">{{ runnerKindLabel }}</span>
            </div>
            <div class="training-job-detail__obs-item">
              <span class="training-job-detail__obs-label">{{ t('training_core.jobDetail.timeline.nodes', '运行节点') }}</span>
              <span class="training-job-detail__obs-value" data-test="job-diagnostics-nodes">
                <template v-if="canOpenNodeControl && assignedNodeLinks.length">
                  <template v-for="(node, index) in assignedNodeLinks" :key="node.uuid">
                    <span v-if="index > 0">, </span>
                    <button
                      type="button"
                      class="training-job-detail__reference-link"
                      :title="t('training_core.jobDetail.resources.openNodeControlHint', '点击打开节点管理面板')"
                      data-test="job-diagnostics-node-link"
                      @click="openNodeControl(node.uuid)"
                    >{{ node.name }}</button>
                  </template>
                </template>
                <template v-else>{{ observabilityNodeSummary }}</template>
              </span>
            </div>
          </div>

          <div v-if="presentedDiagnostics.length" class="training-job-detail__diagnostics mb-4">
            <v-alert
              v-for="diag in presentedDiagnostics"
              :key="diag.raw.code"
              :type="diagnosticType(diag.raw.severity)"
              variant="tonal"
              density="comfortable"
              rounded="lg"
              class="mb-3 training-job-detail__diagnostic-card"
            >
              <template #title>
                <div class="training-job-detail__diagnostic-title">
                  <div class="d-flex align-center flex-wrap ga-2">
                    <span class="training-job-detail__diagnostic-heading">{{ diag.title }}</span>
                    <v-chip
                      v-if="diag.raw.requires_approval"
                      size="x-small"
                      color="warning"
                      variant="tonal"
                    >{{ t('training_core.jobDetail.timeline.requiresApproval', '需审批') }}</v-chip>
                  </div>
                  <div class="d-flex align-center flex-wrap ga-2 training-job-detail__diagnostic-actions">
                    <v-btn
                      v-if="diag.showLogsAction"
                      size="small"
                      variant="flat"
                      :color="diagnosticType(diag.raw.severity)"
                      rounded="lg"
                      class="training-job-detail__diagnostic-primary-btn"
                      prepend-icon="mdi-console-line"
                      @click="openLogsTab"
                    >{{ t('training_core.jobDetail.actions.viewLogs', '查看日志') }}</v-btn>
                    <v-btn
                      v-if="canReplayCleanup(diag.raw)"
                      size="small"
                      variant="tonal"
                      color="warning"
                      rounded="lg"
                      prepend-icon="mdi-broom"
                      :loading="replayingCleanupCode === diag.raw.code"
                      :disabled="Boolean(resolvingDiagnosisCode || replayingCleanupCode)"
                      @click="onReplayCleanup(diag.raw)"
                    >{{ t('training_core.jobDetail.actions.replayCleanup', '重新清理') }}</v-btn>
                    <v-btn
                      v-if="canAdminProject && !diag.raw.resolved_at"
                      size="small"
                      variant="outlined"
                      color="default"
                      rounded="lg"
                      class="training-job-detail__resolve-btn"
                      prepend-icon="mdi-check-circle-outline"
                      :loading="resolvingDiagnosisCode === diag.raw.code"
                      :disabled="Boolean(resolvingDiagnosisCode || replayingCleanupCode)"
                      @click="onResolveDiagnosis(diag.raw, diag.title)"
                    >{{ t('training_core.jobDetail.actions.resolveDiagnosis', '标记已处理') }}</v-btn>
                  </div>
                </div>
              </template>
              <div class="training-job-detail__diagnostic-summary">{{ diag.summary }}</div>
              <div v-if="diag.suggestion" class="training-job-detail__diagnostic-suggestion">{{ diag.suggestion }}</div>
            </v-alert>
          </div>
          <v-alert
            v-else-if="showJobFailureSummary && !timelineLoading"
            type="error"
            variant="tonal"
            density="comfortable"
            rounded="lg"
            class="mb-4"
            data-test="job-diagnostics-failure-fallback"
          >
            <template #title>
              <div class="d-flex align-center justify-space-between flex-wrap ga-2">
                <span>{{ failureTypeLabel }}</span>
                <v-btn
                  size="small"
                  variant="flat"
                  color="error"
                  rounded="lg"
                  prepend-icon="mdi-console-line"
                  @click="openLogsTab"
                >{{ t('training_core.jobDetail.actions.viewLogs', '查看日志') }}</v-btn>
              </div>
            </template>
            <div class="text-body-2" data-test="job-failure-summary-text">{{ failureSummaryText }}</div>
              <details v-if="failureDetailsText" class="training-job-detail__failure-details" data-test="job-failure-details">
                <summary>
                  <span class="training-job-detail__failure-expand">{{ t('training_core.jobDetail.failure.expand', '查看完整错误') }}</span>
                  <span class="training-job-detail__failure-collapse">{{ t('training_core.jobDetail.failure.collapse', '收起错误详情') }}</span>
                </summary>
                <pre>{{ failureDetailsText }}</pre>
              </details>
          </v-alert>

          <div v-if="visibleTimelineItems.length || technicalEventCount" class="training-job-detail__table-frame">
            <div class="training-job-detail__card-heading training-job-detail__card-heading--compact training-job-detail__table-heading">
              <span class="training-job-detail__card-heading-title">
                <v-icon icon="mdi-timeline-text-outline" size="18" class="training-job-detail__card-heading-icon" />
                <span>{{ t('training_core.jobDetail.timeline.stageHistoryTitle', '阶段记录') }}</span>
              </span>
              <v-spacer />
              <v-btn
                v-if="technicalEventCount"
                size="small"
                variant="text"
                :aria-expanded="technicalExpanded"
                :append-icon="technicalExpanded ? 'mdi-chevron-up' : 'mdi-chevron-down'"
                data-test="job-technical-events-toggle"
                @click="toggleTechnicalEvents"
              >{{ t('training_core.jobDetail.timeline.technicalDetails', '详细记录') }}<span v-if="serverTechnicalCount !== null" class="ms-1">({{ serverTechnicalCount }})</span></v-btn>
            </div>
            <v-table v-if="visibleTimelineItems.length" density="compact" class="training-job-detail__results-table training-job-detail__results-table--timeline" data-test="job-stage-history">
              <thead>
                <tr>
                  <th>{{ t('training_core.jobDetail.timeline.headers.phase', '阶段') }}</th>
                  <th>{{ t('training_core.jobDetail.timeline.headers.status', '状态') }}</th>
                  <th>{{ t('training_core.jobDetail.timeline.headers.time', '时间') }}</th>
                  <th>{{ t('training_core.jobDetail.timeline.headers.error', '说明') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in pagedTimelineItems" :key="`${item.phase}-${item.started_at}-${item.audit_event_id}`">
                  <td>
                    <div class="font-weight-medium">{{ timelineLabel(item) }}</div>
                  </td>
                  <td class="training-job-detail__nowrap"><v-chip v-if="item.status" size="small" :color="timelineStatusColor(item.status)" variant="tonal">{{ timelineStatusLabel(item.status) }}</v-chip></td>
                  <td class="training-job-detail__mono training-job-detail__nowrap">
                    <div>{{ formatTimelineTime(item.started_at) }}</div>
                    <div v-if="formatTimelineEndTime(item) !== emptyText" class="text-caption text-medium-emphasis">{{ formatTimelineEndTime(item) }}</div>
                    <div v-if="formatTimelineDuration(item) !== emptyText" class="text-caption text-medium-emphasis">{{ formatTimelineDuration(item) }}</div>
                  </td>
                  <td class="text-caption text-medium-emphasis">
                    <div v-if="timelineActorLabel(item) !== emptyText">{{ timelineActorLabel(item) }}</div>
                    <div v-if="timelineErrorText(item) !== emptyText">{{ timelineErrorText(item) }}</div>
                  </td>
                </tr>
              </tbody>
            </v-table>
            <v-pagination v-if="timelinePageCount > 1" v-model="timelinePage" :length="timelinePageCount" :total-visible="5" density="compact" class="py-2" data-test="job-stage-pagination" />
            <div v-if="hasOlderTimeline" class="d-flex justify-center py-2">
              <v-btn size="small" variant="text" :loading="olderTimelineLoading" :disabled="olderTimelineLoading" @click="loadOlderTimeline">{{ t('training_core.jobDetail.timeline.loadOlderStages', '加载更早阶段') }}</v-btn>
            </div>
            <v-alert v-if="olderTimelineError" type="warning" variant="tonal" density="compact" class="ma-2">
              {{ t('training_core.jobDetail.timeline.loadFailed') }}
              <template #append><v-btn variant="text" size="small" :disabled="olderTimelineLoading" @click="loadOlderTimeline">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
            </v-alert>

            <template v-if="technicalExpanded">
              <v-progress-linear v-if="technicalLoading" indeterminate color="primary" height="2" />
              <v-alert v-if="technicalError" type="warning" variant="tonal" density="compact" class="ma-2">
                {{ t('training_core.jobDetail.timeline.detailsLoadFailed', '无法加载详细记录') }}
                <template #append><v-btn variant="text" size="small" :disabled="technicalLoading" @click="loadTechnicalPage(technicalRequestedPage)">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
              </v-alert>
              <v-table v-if="technicalRows.length" density="compact" class="training-job-detail__results-table training-job-detail__results-table--timeline" data-test="job-technical-events">
                <thead><tr>
                  <th>{{ t('training_core.jobDetail.timeline.events', '事件') }}</th>
                  <th>{{ t('training_core.jobDetail.timeline.headers.time', '时间') }}</th>
                  <th>{{ t('training_core.jobDetail.timeline.headers.error', '说明') }}</th>
                </tr></thead>
                <tbody><tr v-for="item in technicalRows" :key="`${item.phase}-${item.started_at}-${item.audit_event_id}`">
                  <td>{{ timelineEventLabel(item.event_type) }}<v-chip v-if="item.status" size="x-small" :color="timelineStatusColor(item.status)" variant="tonal" class="ms-2">{{ timelineStatusLabel(item.status, true) }}</v-chip></td>
                  <td class="training-job-detail__mono training-job-detail__nowrap">{{ formatTimelineTime(item.started_at) }}</td>
                  <td class="text-caption text-medium-emphasis">
                    <div v-if="timelineActorLabel(item) !== emptyText">{{ timelineActorLabel(item) }}</div>
                    <div v-if="timelineErrorText(item) !== emptyText">{{ timelineErrorText(item) }}</div>
                  </td>
                </tr></tbody>
              </v-table>
              <v-pagination v-if="technicalPageCount > 1" :model-value="technicalPage" :length="technicalPageCount" :total-visible="5" density="compact" :disabled="technicalLoading" class="py-2" @update:model-value="loadTechnicalPage" data-test="job-technical-pagination" />
            </template>
          </div>
          <div v-else-if="timeline && !timelineLoadError && !timelineLoading" class="training-job-detail__results-empty">
            <div class="training-job-detail__empty-icon"><v-icon icon="mdi-timeline-clock-outline" size="22" /></div>
            <span>{{ t('training_core.jobDetail.timeline.empty', '暂无阶段记录') }}</span>
          </div>

        </div>
      </v-window-item>
      <v-window-item v-if="canReadArtifacts" value="artifacts" :transition="false" :reverse-transition="false">
        <v-progress-linear v-if="artifactLoading" height="2" indeterminate color="primary" :aria-label="t('training_core.common.loading', '加载中...')" class="mb-3" />
        <v-alert v-if="artifactLoadError" type="warning" variant="tonal" density="compact" rounded="lg" class="mb-3">
          {{ resultListError('artifacts') }}
          <template #append><v-btn color="warning" rounded="lg" size="small" variant="text" :loading="artifactLoading" @click="retryResultList('artifacts')">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
        </v-alert>
        <JobArtifactsTable v-if="artifacts.length" :items="artifacts" :busy="artifactActionBusy" :downloading-id="downloadingArtifactId" @download="onDownloadArtifact" />
        <div v-else-if="!artifactLoadError && !artifactLoading" class="training-job-detail__results-empty">
          <StateIllustration name="no-artifacts" :width="140" />
          <span>{{ t('training_core.jobDetail.artifacts.empty', '暂无产出物') }}</span>
        </div>
      </v-window-item>
      <v-window-item v-if="canReadArtifacts" value="checkpoints" :transition="false" :reverse-transition="false">
        <v-progress-linear v-if="checkpointLoading" height="2" indeterminate color="primary" :aria-label="t('training_core.common.loading', '加载中...')" class="mb-3" />
        <v-alert v-if="checkpointLoadError" type="warning" variant="tonal" density="compact" rounded="lg" class="mb-3">
          {{ resultListError('checkpoints') }}
          <template #append><v-btn color="warning" rounded="lg" size="small" variant="text" :loading="checkpointLoading" @click="retryResultList('checkpoints')">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
        </v-alert>
        <JobCheckpointsTable v-if="checkpoints.length" :items="checkpoints" :can-write="canWriteArtifacts" :busy="artifactActionBusy" :downloading-id="downloadingArtifactId" :marking-id="markingCheckpointId" @download="onDownloadArtifact" @mark="onMarkCheckpoint" />
        <div v-else-if="!checkpointLoadError && !checkpointLoading" class="training-job-detail__results-empty">
          <StateIllustration name="no-artifacts" :width="140" />
          <span>{{ t('training_core.jobDetail.checkpoints.empty', '暂无 Checkpoint') }}</span>
        </div>
      </v-window-item>
      <v-window-item v-if="canReadModels" value="models" :transition="false" :reverse-transition="false">
        <v-progress-linear v-if="modelLoading" height="2" indeterminate color="primary" :aria-label="t('training_core.common.loading', '加载中...')" class="mb-3" />
        <v-alert v-if="modelLoadError" type="warning" variant="tonal" density="compact" rounded="lg" class="mb-3">
          {{ resultListError('models') }}
          <template #append><v-btn color="warning" rounded="lg" size="small" variant="text" :loading="modelLoading" @click="retryResultList('models')">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
        </v-alert>
        <div v-if="modelVersions.length" class="training-job-detail__table-frame">
          <v-table density="compact" class="training-job-detail__results-table training-job-detail__results-table--models">
            <thead>
              <tr>
                <th>{{ t('training_core.jobDetail.models.headers.version', '版本') }}</th>
                <th>{{ t('training_core.jobDetail.models.headers.status', '状态') }}</th>
                <th>{{ t('training_core.jobDetail.models.headers.approval', '审批') }}</th>
                <th>{{ t('training_core.jobDetail.models.headers.createdAt', '创建时间') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in modelVersions" :key="item.id">
                <td class="training-job-detail__mono font-weight-medium">{{ item.version_name }}</td>
                <td><v-chip size="small" variant="tonal" :color="modelStatusColor(item.status)">{{ modelStatusLabel(item.status) }}</v-chip></td>
                <td><v-chip size="small" variant="tonal" :color="approvalStateColor(item.approval_state)">{{ approvalStateLabel(item.approval_state) }}</v-chip></td>
                <td class="training-job-detail__mono">{{ formatTime(item.created_at) }}</td>
              </tr>
            </tbody>
          </v-table>
        </div>
        <div v-else-if="!modelLoadError && !modelLoading" class="training-job-detail__results-empty">
          <StateIllustration name="no-models" :width="140" />
          <span>{{ t('training_core.jobDetail.models.empty', '暂无模型版本') }}</span>
        </div>
      </v-window-item>
      <v-window-item value="resources" :transition="false" :reverse-transition="false">
        <div
          v-if="canReadTracking"
          class="d-flex align-center justify-space-between flex-wrap ga-2 mb-3 text-body-2 text-medium-emphasis"
          data-test="resources-to-metrics-hint"
        >
          <span>{{ t('training_core.jobDetail.resources.metricsHint', '需要查看训练 loss / accuracy 等标量曲线？') }}</span>
          <v-btn
            size="small"
            variant="tonal"
            color="primary"
            prepend-icon="mdi-chart-line"
            @click="activeTab = 'metrics'"
          >
            {{ t('training_core.jobDetail.resources.openMetricsTab', '查看训练曲线') }}
          </v-btn>
        </div>
        <JobResourceCharts
          v-if="activeTab === 'resources'"
          :job-id="jobId"
          :job-state="job.compute_released === true && ['finalizing', 'artifact_collection_paused'].includes(publicExecutionPhase) ? 'finalizing' : job.state"
          :cpu-only="job.gpu_request?.kind === 'cpu' || job.gpu_request?.vendor === 'cpu'"
        />
      </v-window-item>
      <v-window-item v-if="canReadTracking" value="metrics" :transition="false" :reverse-transition="false">
        <v-progress-linear v-if="linkedRunLoading" height="2" indeterminate color="primary" :aria-label="t('training_core.common.loading', '加载中...')" class="mb-3" />
        <v-alert v-if="linkedRunError" type="warning" variant="tonal" density="compact" rounded="lg" class="mb-3">
          {{ t('training_core.jobDetail.metrics.loadFailed', '训练曲线加载失败，请重试') }}
          <template #append><v-btn color="warning" rounded="lg" size="small" variant="text" :loading="linkedRunLoading" @click="loadLinkedRun">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
        </v-alert>
        <div class="training-job-detail__metrics-card" data-test="job-metrics-surface">
          <div v-if="activeTab === 'metrics'" v-show="!jobMetricsCoveredByRun" data-test="job-metric-section">
            <JobMetricPanel
              :job-id="jobId"
              :finished="terminalStates.has(job.state)"
              :hide-when-empty="Boolean(linkedRunId) || linkedRunLoading"
              @metrics-loaded="onJobMetricsLoaded"
            />
          </div>
          <div
            v-if="linkedRunId"
            class="training-job-detail__metrics-section"
            :class="{ 'training-job-detail__metrics-section--divided': showJobMetricSectionDivider }"
          >
            <div class="d-flex align-center justify-space-between flex-wrap ga-2 mb-3">
              <span class="text-subtitle-2">{{ runMetricsSectionTitle }}</span>
              <v-btn
                size="small"
                variant="text"
                color="primary"
                append-icon="mdi-open-in-new"
                @click="router.push(`/plugins/training-core/runs/${encodeURIComponent(linkedRunId)}`)"
              >
                {{ t('training_core.jobDetail.metrics.openRun', '查看 Run 详情') }}
              </v-btn>
            </div>
            <RunMetricPanel
              v-if="activeTab === 'metrics' && linkedRunId"
              :run-id="linkedRunId"
              :job-id="jobId"
              :poll="activeTab === 'metrics' && !terminalStates.has(job.state)"
              @metrics-loaded="onRunMetricsLoaded"
            />
          </div>
        </div>
      </v-window-item>
    </v-window>

    <v-dialog v-if="canCancelJob" v-model="stopDialog" :persistent="lifecycleBusy" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_core.jobDetail.stopDialog.title', '停止训练任务') }}</v-card-title>
        <v-card-text>
          {{ isCpuJob
            ? t('training_core.jobDetail.stopDialog.cpuDescription', '系统会向 Runner 发送停止信号。若任务未在超时时间内退出，将进入强制清理流程。')
            : t('training_core.jobDetail.stopDialog.description', '系统会向 Runner 发送停止信号并释放 GPU。若任务未在超时时间内退出，将进入强制清理流程。') }}
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="lifecycleBusy" @click="stopDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="warning" :loading="cancelling" :disabled="lifecycleBusy" @click="onCancel">{{ t('training_core.jobDetail.actions.confirmStop', '确认停止') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-if="canSubmitJob" v-model="archiveDialog" :persistent="lifecycleBusy" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_core.jobDetail.archiveDialog.title', '从实验列表移除') }}</v-card-title>
        <v-card-text>
          {{ t('training_core.jobDetail.archiveDialog.description', '任务会从实验默认列表中隐藏，但日志、指标、产物、Checkpoint 和审计记录仍会保留，可通过直接链接继续查看。') }}
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="lifecycleBusy" @click="archiveDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="warning" :loading="archiving" :disabled="lifecycleBusy" @click="onArchive">{{ t('training_core.jobDetail.actions.archive', '从实验列表移除') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-if="canSubmitJob" v-model="cloneDialog" :persistent="lifecycleBusy" max-width="620">
      <v-card>
        <v-card-title>{{ t('training_core.jobDetail.clone.title', '克隆训练任务') }}</v-card-title>
        <v-form @submit.prevent="onClone">
        <v-card-text class="training-job-detail__clone-form">
          <v-alert v-if="cloneErrors.source" type="warning" variant="tonal" density="compact" class="mb-3">{{ cloneErrors.source }}</v-alert>
          <v-text-field v-model.trim="cloneForm.entrypoint" :disabled="lifecycleBusy" :error-messages="cloneErrors.entrypoint" :label="t('training_core.jobDetail.clone.entrypoint', '入口命令')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
          <v-row>
            <v-col cols="12" sm="4">
              <v-text-field v-model.number="cloneForm.gpuCount" :disabled="lifecycleBusy" :error-messages="cloneErrors.gpuCount" :label="t('training_core.jobDetail.clone.gpuCount', 'GPU 数量')" type="number" min="1" max="4096" step="1" variant="outlined" density="comfortable" hide-details="auto" required />
            </v-col>
            <v-col cols="12" sm="4">
              <v-text-field v-model.number="cloneForm.priority" :disabled="lifecycleBusy" :error-messages="cloneErrors.priority" :label="t('training_core.jobDetail.clone.priority', '优先级')" type="number" min="-1000" max="1000" step="1" variant="outlined" density="comfortable" hide-details="auto" />
            </v-col>
            <v-col cols="12" sm="4">
              <v-text-field v-model.number="cloneForm.maxRuntimeSeconds" :disabled="lifecycleBusy" :error-messages="cloneErrors.maxRuntimeSeconds" :label="t('training_core.jobDetail.clone.maxRuntimeSeconds', '最大运行时长（秒）')" type="number" min="0" max="604800" step="1" variant="outlined" density="comfortable" hide-details="auto" />
            </v-col>
          </v-row>
          <v-select
            v-model="cloneForm.resumeCheckpointId"
            :disabled="lifecycleBusy || checkpointLoading || checkpointLoadError"
            :loading="checkpointLoading"
            :error-messages="cloneErrors.resumeCheckpointId"
            :items="checkpointOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.jobDetail.clone.resumeCheckpoint', '从 Checkpoint 恢复（可选）')"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            clearable
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="lifecycleBusy" @click="cloneDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" type="submit" :loading="cloning" :disabled="lifecycleBusy">{{ t('training_core.jobDetail.clone.submit', '提交克隆') }}</v-btn>
        </v-card-actions>
        </v-form>
       </v-card>
    </v-dialog>

    </template>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import JobLifecycleRail from './components/JobLifecycleRail.vue'
import JobDetailHeader from './components/JobDetailHeader.vue'
import JobArtifactsTable from './components/JobArtifactsTable.vue'
import JobCheckpointsTable from './components/JobCheckpointsTable.vue'
import type { JobArtifactItem as ArtifactItem, JobCheckpointItem as CheckpointItem } from './types/jobResults.ts'
import LogTail from './components/LogTail.vue'
import JobResourceCharts from './components/JobResourceCharts.vue'
import RunMetricPanel from './RunMetricPanel.vue'
import JobMetricPanel from './components/JobMetricPanel.vue'
import type { MetricCoverage, MetricCoverageSeries } from './components/MetricChartGrid.vue'
import UserIdentity, { type UserIdentitySnapshot } from './components/UserIdentity.vue'
import {
  DIAGNOSTIC_LOG_CODES,
  classifyTimelineActor,
  humanizeTimelineError,
  isRawEventIdentifier,
} from './utils/timelinePresentation.ts'
import { trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingPolling } from './composables/useTrainingPolling.ts'
import { useJobTelemetryStream, type JobTelemetryKind } from './composables/useJobTelemetryStream.ts'
import type { ArtifactOutputResult } from './types/artifactDelivery.ts'
import { useJobResultList } from './composables/useJobResultList.ts'
import { useJobTimeline } from './composables/useJobTimeline.ts'
import { useJobArtifactActions } from './composables/useJobArtifactActions.ts'
import { useJobLifecycleActions } from './composables/useJobLifecycleActions.ts'
import { useJobDelete } from './composables/useJobDelete.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { resolveEnvironmentPresetPages } from './utils/environmentPresetLocation.ts'
import { canonicalUuid, sameUuid } from './utils/uuid.ts'
import { formatJobPriority } from './utils/jobPriority.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

const route = useRoute()
const router = useRouter()
const { apiCall, confirm, showSuccess, showWarning, showInfo, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

type TrainingJobState = 'queued' | 'allocating' | 'dispatching' | 'running' | 'completed' | 'failed' | 'cancelled' | 'preempted' | 'pending_approval' | 'blocked_no_runner' | 'pending_approval_unavailable'
type TimelineStepState = 'queued' | 'allocating' | 'dispatching' | 'running' | 'completed'

interface TrainingGpuRequest {
  kind?: string
  count?: number | string
  vendor?: string
  model?: string
  architecture?: string
  sdk?: string
  memory_gb?: number | string
  min_memory_gb?: number | string
  mig_profile?: string
}

interface TrainingJobDetailItem {
  can_delete?: boolean
  delete_block_reason?: string
  artifact_outputs?: ArtifactOutputResult[]
  artifact_collection_paused?: boolean
  artifact_collection_recoverable?: boolean
  artifact_collection_pause_reason?: string | null
  id: string
  experiment_id: string
  project_id: string
  submitted_by_user_id: number | string
  submitted_by?: UserIdentitySnapshot | null
  submitted_via?: string | null
  agent_session_id?: string | null
  parent_job_id?: string | null
  derived_from_job_id?: string | null
  clone_source_job_id?: string | null
  retry_attempt?: number | string | null
  lineage_kind?: string | null
  auto_retry_enabled?: boolean
  auto_retry_max_attempts?: number
  auto_retry_backoff_seconds?: number
  auto_retry_failure_types?: string[]
  auto_retry_exhausted_at?: string | null
  failure_type?: string | null
  failure_reason?: string | null
  resume_checkpoint_id?: string | null
  state: TrainingJobState | string
  execution_phase?: string
  execution_stage?: string
  actual_started_at?: string | null
  actual_finished_at?: string | null
  compute_released?: boolean
  lifecycle_timestamps?: Partial<Record<'queued' | 'scheduling' | 'initializing' | 'running' | 'completed', string | null>>
  waiting_reason?: string | null
  priority?: number | string | null
  version?: number | string | null
  gpu_request?: TrainingGpuRequest | null
  node_constraint?: Record<string, unknown> | null
  estimated_gpu_hours?: string | null
  reserved_gpu_hours?: string | null
  actual_gpu_hours?: string | null
  max_runtime_seconds?: number | string | null
  env_preset_version_id?: string | null
  env_preset_version_label?: string | null
  env_preset_id?: string | null
  dataset_version_ids?: string[]
  dataset_version_labels?: Array<string | null>
  dataset_version_refs?: Array<{
    version_id: string
    dataset_id?: string | null
    dataset_name?: string | null
    version?: string | null
    label?: string | null
    tags?: string[]
    branch_name?: string | null
    is_content_hash?: boolean
    archived?: boolean
  }>
  name?: string | null
  entrypoint?: string | null
  args?: string[]
  env_vars?: Record<string, unknown>
  secret_refs?: string[]
  secret_ref_labels?: Array<string | null>
  secret_env_names?: string[]
  assigned_gpus?: Array<{ vendor: string; model: string; memory_bytes: number; state: string; mig_profile?: string }>
  assigned_compute?: Array<{ cpu_cores: number; memory_bytes: number; state?: 'active' | 'reserved' | 'released' }>
  working_dir?: string | null
  timeout_seconds?: number | string | null
  repro_bundle?: Record<string, unknown> | null
  assigned_node_uuids?: string[]
  assigned_nodes?: Array<{ uuid: string; name: string; online: boolean }>
  distributed_nodes?: Record<string, { name: string }>
  distributed_network?: {
    ready: boolean
    links: Array<{ source: string; target: string; connect_us: number; throughput_kbps: number }>
  }
  assigned_gpu_alloc_ids?: string[]
  runner_exec_handle?: string | null
  runner_kind?: string | null
  submitted_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  exit_code?: number | string | null
  archived_at?: string | null
  archived_by_user_id?: number | string | null
  idempotency_key?: string | null
}

interface ListResponse<TItem> {
  list?: TItem[]
  total?: number
}

interface RelatedProjectSummary {
  id: string
  name: string
}

interface RelatedExperimentSummary {
  id: string
  project_id: string
  name: string
}


interface ModelVersionItem {
  id: string
  version_name: string
  status: string
  approval_state: string
  git_commit_sha?: string | null
  created_at?: string | null
}

interface TimelineObservability {
  outbox_event_count?: number
  technical_event_count?: number
  log_chunk_count?: number
  has_runner_exec_handle?: boolean
  assigned_node_uuids?: string[]
  /** 最近一次派发标识；管理员重置 uncertain 派发缓存时使用。 */
  dispatch_id?: string
}

interface DiagnosticItem {
  id?: string
  code: string
  title: string
  severity: string
  summary: string
  suggestion?: string
  requires_approval?: boolean
  resolved_at?: string | null
}

interface TimelineItem {
  phase?: string
  label: string
  status: string
  started_at?: string | null
  ended_at?: string | null
  duration_seconds?: number | string | null
  actor?: string | null
  error_code?: string | null
  error_summary?: string | null
  event_type?: string | null
  audit_event_id?: string | null
}

interface JobTimelineResponse {
  job_id?: string
  project_id?: string
  state?: string
  timeline: TimelineItem[]
  diagnostics: DiagnosticItem[]
  timeline_page?: number
  timeline_limit?: number
  timeline_total?: number
  timeline_has_more?: boolean
  observability?: TimelineObservability
}

interface TechnicalTimelineResponse {
  job_id: string
  events: TimelineItem[]
  page: number
  limit: number
  total: number
  has_more: boolean
}

interface CleanupReplayResponse {
  state?: string
  replayed?: boolean
  approval_id?: string
  runner_plugin_id?: string
  idempotency_replay?: boolean
}

interface TimelineStep {
  state: TimelineStepState
  label: string
  icon: string
  detail?: string
  reached?: boolean
}

interface PresentedDiagnostic {
  raw: DiagnosticItem
  title: string
  summary: string
  suggestion: string
  showLogsAction: boolean
}

interface LoadOptions {
  reschedule?: boolean
}

const emptyText = '—'

const job = ref<TrainingJobDetailItem | null>(null)
const projectName = ref('')
const experimentName = ref('')
const pageLoading = ref(true)
const pageError = ref('')
const pageErrorRetryable = ref(false)
const pageRetrying = ref(false)
const resolvingDiagnosisCode = ref('')
const replayingCleanupCode = ref('')
const artifactResults = useJobResultList<ArtifactItem>()
const checkpointResults = useJobResultList<CheckpointItem>()
const modelResults = useJobResultList<ModelVersionItem>()
const artifacts = artifactResults.items
const checkpoints = checkpointResults.items
const modelVersions = modelResults.items
const artifactLoading = artifactResults.loading
const checkpointLoading = checkpointResults.loading
const modelLoading = modelResults.loading
const artifactLoadError = artifactResults.loadError
const checkpointLoadError = checkpointResults.loadError
const modelLoadError = modelResults.loadError
const timelineRead = useJobTimeline<JobTimelineResponse>()
const timeline = timelineRead.data
const timelineLoading = timelineRead.loading
const timelineLoadError = timelineRead.loadError
const TIMELINE_PAGE_SIZE = 30
const TECHNICAL_PAGE_SIZE = 50
const timelinePage = ref(1)
const olderTimelineItems = ref<TimelineItem[]>([])
const olderTimelinePage = ref<number | null>(null)
const olderTimelineHasMore = ref(false)
const olderTimelineLoading = ref(false)
const olderTimelineError = ref(false)
let olderTimelineController: AbortController | null = null
let olderTimelineGeneration = 0
const technicalExpanded = ref(false)
const technicalLoading = ref(false)
const technicalError = ref(false)
const technicalPage = ref(1)
const technicalRequestedPage = ref(1)
const technicalEvents = ref<TimelineItem[]>([])
const technicalTotal = ref(0)
let technicalController: AbortController | null = null
let technicalGeneration = 0
const terminalStates = new Set<string>(['completed', 'failed', 'cancelled', 'preempted'])
const copiedOverviewKey = ref('')
let overviewCopyTimer: number | null = null

onBeforeUnmount(() => {
  abortSseRefreshes()
  timelineRead.reset()
  resetTechnicalEvents()
  resetOlderTimeline()
  linkedRunController?.abort()
  linkedRunController = null
  linkedRunSerial += 1
  if (overviewCopyTimer !== null) window.clearTimeout(overviewCopyTimer)
})

function navigateToCrumb(path: string): void {
  void router.push(path)
}

async function copyOverviewValue(key: string, value: string): Promise<void> {
  if (!value) return
  try {
    await navigator.clipboard?.writeText(value)
    copiedOverviewKey.value = key
    if (overviewCopyTimer !== null) window.clearTimeout(overviewCopyTimer)
    overviewCopyTimer = window.setTimeout(() => { copiedOverviewKey.value = '' }, 1600)
  } catch {
    copiedOverviewKey.value = ''
  }
}

const jobId = computed(() => trainingRouteParam(route, 'jobId'))
const { goBack } = useTrainingPageBack({
  fallback: () => {
    if (job.value?.experiment_id) return `/plugins/training-core/experiments/${job.value.experiment_id}`
    if (job.value?.project_id) return `/plugins/training-core/projects/${job.value.project_id}`
    return '/plugins/training-core/projects'
  },
  excludeBackPatterns: () => [/\/experiments\/[^/]+\/jobs\/submit$/],
})
const canSubmitJob = computed(() => hasPermission('plugin.training-core.job.submit'))
const canCancelJob = computed(() => hasPermission('plugin.training-core.job.cancel'))
const canReadArtifacts = computed(() => hasPermission('plugin.training-core.artifact.read'))
const failedRequiredOutputs = computed(() => {
  const outputs = job.value?.artifact_outputs
  if (!canReadArtifacts.value || !Array.isArray(outputs)) return []
  return outputs.filter(output => output && output.required === true && typeof output.name === 'string' && typeof output.path === 'string'
    && (output.status === 'missing' || output.status === 'failed'))
})
const canWriteArtifacts = computed(() => hasPermission('plugin.training-core.artifact.write'))
const artifactRecoveryBusy = ref(false)
const artifactDiscardBusy = ref(false)
const { confirmPendingApproval: confirmArtifactDiscard } = useTrainingApi()
async function discardArtifactPublication(): Promise<void> {
  const target = jobId.value
  if (!target || !job.value?.artifact_collection_paused || !hasPermission('plugin.training-core.job.delete') || artifactDiscardBusy.value || artifactRecoveryBusy.value) return
  artifactDiscardBusy.value = true
  try {
    if (!await confirm(t('training_core.artifactDelivery.discardUnpublished'), t('training_core.artifactDelivery.discardConfirm'), 'error')) return
    if (jobId.value !== target || !job.value?.artifact_collection_paused || !hasPermission('plugin.training-core.job.delete')) return
    const response = await apiCall<{ state: string; approval_id: string }>(c => c.post<{ state: string; approval_id: string }>(trainingEndpoints.jobs.discardArtifactCollection(target), {confirm_discard:true, request_token:crypto.randomUUID()}))
    if (jobId.value !== target || !response) return
    if (response.state === 'pending' && response.approval_id && confirmArtifactDiscard) await confirmArtifactDiscard(response.approval_id)
    if (jobId.value === target) await load()
  } catch {
    // Retain the paused display on a failed request or denied approval.
  } finally {
    artifactDiscardBusy.value = false
  }
}

async function resumeArtifactPublication(): Promise<void> {
  if (!jobId.value || !job.value?.artifact_collection_recoverable || !canWriteArtifacts.value || artifactRecoveryBusy.value) return
  const target = jobId.value
  artifactRecoveryBusy.value = true
  try {
    const response = await apiCall<{ accepted: boolean }>(c => c.post<{ accepted: boolean }>(trainingEndpoints.jobs.retryArtifactCollection(target)))
    if (response?.accepted === true && jobId.value === target) await load()
  } catch {
    // The API reports the failure; keep the paused state and retry action.
  } finally {
    artifactRecoveryBusy.value = false
  }
}

const canReadModels = computed(() => hasPermission('plugin.training-core.model.read'))
const canReadTracking = computed(() => hasPermission('plugin.training-core.tracking.read'))
const linkedRunId = ref('')
const linkedRunLoading = ref(false)
const linkedRunError = ref(false)
const jobMetricCoverage = ref<MetricCoverage>({complete: false, entries: []})
const runMetricCoverage = ref<MetricCoverage>({complete: false, entries: []})
function coversMetricSamples(candidate: MetricCoverageSeries, expected: MetricCoverageSeries): boolean {
  if (candidate.name !== expected.name || candidate.source !== 'runner' || !expected.points.length) return false
  const counts = new Map<string, number>()
  for (const [step, value] of candidate.points) {
    const key = JSON.stringify([step, value])
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  for (const [step, value] of expected.points) {
    const key = JSON.stringify([step, value])
    const remaining = counts.get(key) ?? 0
    if (!remaining) return false
    counts.set(key, remaining - 1)
  }
  return true
}
const jobMetricsCoveredByRun = computed(() => {
  const jobMetrics = jobMetricCoverage.value
  const runMetrics = runMetricCoverage.value
  if (!linkedRunId.value || !jobMetrics.complete || !runMetrics.complete || !jobMetrics.entries.length) return false
  return jobMetrics.entries.every(item => runMetrics.entries.some(series => coversMetricSamples(series, item)))
})
const showJobMetricSectionDivider = computed(() => jobMetricCoverage.value.entries.length > 0 && !jobMetricsCoveredByRun.value)
const runMetricsSectionTitle = computed(() => {
  const entries = runMetricCoverage.value.entries
  if (entries.length && entries.every(entry => entry.source === 'sdk')) return t('training_core.jobDetail.metrics.sdkCurves', 'SDK 上报曲线')
  return t('training_core.jobDetail.tabs.metrics', '训练曲线')
})
function verifiedMetricCoverage(value: MetricCoverage): MetricCoverage {
  if (!value || typeof value.complete !== 'boolean' || !Array.isArray(value.entries) || !value.entries.every(entry =>
    entry && typeof entry.name === 'string' && typeof entry.source === 'string' && Array.isArray(entry.points)
    && entry.points.every(point => Array.isArray(point) && Number.isSafeInteger(point[0]) && Number.isFinite(point[1])))) {
    return {complete: false, entries: []}
  }
  return value
}
function onJobMetricsLoaded(coverage: MetricCoverage): void {
  jobMetricCoverage.value = verifiedMetricCoverage(coverage)
}
function onRunMetricsLoaded(coverage: MetricCoverage): void {
  runMetricCoverage.value = verifiedMetricCoverage(coverage)
}
let linkedRunSerial = 0
let linkedRunController: AbortController | null = null
const { downloadingArtifactId, markingCheckpointId, busy: artifactActionBusy,
  onDownloadArtifact, onMarkCheckpoint } = useJobArtifactActions({
  jobId: computed(() => job.value?.id || ''), projectId: computed(() => job.value?.project_id || ''),
  artifacts, checkpoints, canRead: canReadArtifacts, canWrite: canWriteArtifacts,
  reload: loadArtifacts,
})
const activeTab = ref(routeTab())
const canAdminProject = computed(() => hasPermission('plugin.training-core.project.admin'))
const canAdminScheduler = computed(() => hasPermission('plugin.training-core.training.scheduler.admin'))
const { stopDialog, archiveDialog, cloneDialog, cancelling, archiving, retrying, cloning, cloneForm, cloneErrors,
  busy: lifecycleBusy, canStop, canArchive, canRetry, requestStop, requestArchive, openCloneDialog,
  onCancel, onArchive, onRetry, onClone } = useJobLifecycleActions({
  job, canRead: computed(() => hasPermission('plugin.training-core.job.read')), canSubmit: canSubmitJob, canCancel: canCancelJob,
  checkpointIds: computed(() => checkpoints.value.map(item => item.id)),
  canReadCheckpoints: canReadArtifacts,
  canResume: computed(() => canReadArtifacts.value && !checkpointLoading.value && !checkpointLoadError.value),
  reload: load, navigate: path => router.push(path),
})
const { canDelete: canDeleteTask, blockReason: deleteBlockReason, deleting: deletingTask, requestDelete: requestDeleteTask } = useJobDelete({
  job, canDeletePermission: computed(() => hasPermission('plugin.training-core.job.delete')),
  lifecycleBusy, navigate: path => router.push(path),
})
const jobDisplayName = computed(() => {
  const name = String(job.value?.name || '').trim()
  if (name) return name
  const entrypoint = String(job.value?.entrypoint || '').trim()
  if (!entrypoint) return t('training_core.jobDetail.title', '训练任务')
  const configMatch = entrypoint.match(/(?:^|\s)(?:--config|-c)(?:=|\s+)([^\s]+)/)
  const commandTokens = entrypoint.split(/\s+/).filter(Boolean)
  const executable = commandTokens[0]?.split('/').pop() || ''
  const scriptToken = commandTokens.slice(1).find(token => !token.startsWith('-') && /\.(?:py|sh|pl|r)$/i.test(token))
  const command = (scriptToken?.split('/').pop() || executable).replace(/\.[^.]+$/, '')
  const config = configMatch?.[1]?.split('/').pop()?.replace(/\.[^.]+$/, '') || ''
  const dataset = String(job.value?.dataset_version_labels?.[0] || '').trim()
    .replace(/\s+/g, '-')
    .replace(/[^\p{L}\p{N}_.-]+/gu, '')
  if (config && dataset && command) return `${config}-${dataset}-${command}`
  if (config && command) return `${config} · ${command}`
  return command || entrypoint
})
const authoritativeStartedAt = computed(() => (
  job.value?.actual_started_at !== undefined
    ? job.value.actual_started_at
    : job.value?.started_at ?? null
))
const runDurationText = computed(() => {
  const startedAt = authoritativeStartedAt.value
  if (!startedAt) return emptyText
  const startMs = new Date(startedAt).getTime()
  const finishedAt = job.value?.finished_at || job.value?.actual_finished_at
  const endMs = finishedAt ? new Date(finishedAt).getTime() : Date.now()
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs < startMs) return emptyText
  return formatDuration(Math.round((endMs - startMs) / 1000))
})
const isCpuJob = computed(() => job.value?.gpu_request?.kind === 'cpu' || job.value?.gpu_request?.vendor === 'cpu')
function positiveNumber(value: unknown): number {
  if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return 0
  const result = Number(value)
  return Number.isFinite(result) && result > 0 ? result : 0
}
function sizeGiB(bytes: number): number { return Math.round(bytes / (1024 ** 3) * 10) / 10 }

const gpuConfigurationLabel = computed(() => {
  const allocations = job.value?.assigned_gpus || []
  const current = allocations.filter(item => item.state === 'active' || item.state === 'reserved')
  const actual = current.length ? current : allocations
  if (actual.length) {
    const groups = new Map<string, number>()
    for (const item of actual) {
      const model = String(item.model || item.vendor || '').trim()
        || t('training_core.jobDetail.configuration.unknownGpu', '型号未知')
      groups.set(model, (groups.get(model) || 0) + 1)
    }
    return Array.from(groups, ([model, count]) => `${model} × ${count}`).join(' · ')
  }
  const request = job.value?.gpu_request
  if (!request) return emptyText
  if (request.kind === 'cpu' || request.vendor === 'cpu') {
    return t('training_core.jobDetail.configuration.cpuRequest', '仅使用 CPU（单节点）')
  }
  const model = String(request.model || '').trim()
    || t('training_core.jobDetail.configuration.automaticGpu', '自动选择')
  const count = positiveNumber(request.count)
  const minimum = positiveNumber(request.min_memory_gb ?? request.memory_gb)
  const constraints = [request.vendor, request.architecture, request.mig_profile,
    minimum > 0 ? t('training_core.jobDetail.configuration.minVram', '显存 ≥ {size} GiB', { size: minimum }) : '',
  ].filter(Boolean)
  return [count ? `${model} × ${count}` : model, ...constraints].join(' / ')
})

const computeConfigurationLabel = computed(() => {
  const compute = job.value?.node_constraint?.compute as Record<string, unknown> | undefined
  const cpuModel = typeof compute?.cpu_model === 'string' ? compute.cpu_model.trim() : ''
  const requestedCores = positiveNumber(compute?.cpu_cores)
  const requestedMemory = positiveNumber(compute?.memory_gib)
  const reservations = job.value?.assigned_compute || []
  const current = reservations.filter(item => item.state !== 'released')
  const reserved = current.length ? current : reservations
  const actualCores = reserved.reduce((total, item) => total + positiveNumber(item.cpu_cores), 0)
  const actualBytes = reserved.reduce((total, item) => total + positiveNumber(item.memory_bytes), 0)
  const cores = actualCores || requestedCores
  const memory = actualBytes > 0 ? sizeGiB(actualBytes) : requestedMemory
  const values = [cpuModel,
    cores > 0 ? t('training_core.jobDetail.configuration.cpuCores', '{count} CPU 核心', { count: cores }) : '',
    memory > 0 ? t('training_core.jobDetail.configuration.memory', '{size} GiB 内存', { size: memory }) : '',
  ].filter(Boolean)
  if (cores > 0 || memory > 0) return values.join(' / ')
  if (job.value?.state === 'queued' || job.value?.state === 'allocating'
    || job.value?.state === 'pending_approval' || job.value?.state === 'blocked_no_runner'
    || job.value?.state === 'pending_approval_unavailable') {
    return [cpuModel, t('training_core.jobDetail.configuration.computePending', '等待自动分配')].filter(Boolean).join(' / ')
  }
  return [cpuModel, t('training_core.jobDetail.configuration.computeUnavailable', '—（未记录任务限额）')].filter(Boolean).join(' / ')
})
const environmentEntries = computed(() => {
  const secretNames = new Set(job.value?.secret_env_names || (job.value?.secret_refs || []).filter(name => /^[A-Za-z_][A-Za-z0-9_]*$/.test(name)))
  // Older submissions can contain user-typed credentials in plain env_vars.
  for (const name of Object.keys(job.value?.env_vars || {})) {
    if (/(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|API_KEY|ACCESS_KEY|CREDENTIALS?|AUTHORIZATION)(?:_|$)/i.test(name)) secretNames.add(name)
  }
  const plain = Object.entries(job.value?.env_vars || {})
    .filter(([name]) => !secretNames.has(name))
    .map(([name, value]) => ({ name, value: String(value ?? ''), secret: false }))
  return [...plain, ...Array.from(secretNames, name => ({ name, value: '', secret: true }))]
    .sort((a, b) => a.name.localeCompare(b.name))
})
const publicExecutionPhase = computed(() => {
  const phase = job.value?.execution_phase
  return phase || String(job.value?.state || 'queued')
})
const visibleExecutionPhase = computed(() => publicExecutionPhase.value === 'finalizing' && job.value?.artifact_collection_paused
  ? 'artifact_collection_paused' : publicExecutionPhase.value)
const artifactPauseReasonKey = computed(() => {
  const reason = job.value?.artifact_collection_pause_reason
  return reason === 'source_missing' || reason === 'runtime_metadata_missing' || reason === 'output_not_verified'
    ? `training_core.artifactDelivery.pauseReasons.${reason}`
    : 'training_core.artifactDelivery.publicationPaused'
})
const canOpenNodeControl = computed(() => hasPermission('node.view') || hasPermission('node.edit'))
const assignedNodeLinks = computed(() => {
  const nodes = job.value?.assigned_nodes || []
  const seen = new Set<string>()
  const result: Array<{ uuid: string; name: string }> = []
  for (const node of nodes) {
    const uuid = String(node.uuid || '').trim()
    const name = String(node.name || '').trim()
    if (!uuid || !name || looksLikeInternalReference(name) || seen.has(uuid)) continue
    seen.add(uuid)
    result.push({ uuid, name })
  }
  return result
})
function openNodeControl(nodeUuid: string): void {
  if (!canOpenNodeControl.value) return
  const uuid = String(nodeUuid || '').trim()
  if (!uuid) return
  void router.push({ path: '/node_manager/node', query: { uuid } })
}
const assignedNodeSummary = computed(() => {
  if (assignedNodeLinks.value.length) return assignedNodeLinks.value.map(node => node.name).join(', ')
  const count = timeline.value?.observability?.assigned_node_uuids?.length
    || job.value?.assigned_node_uuids?.length
    || 0
  return count
    ? t('training_core.jobDetail.timeline.nodeCount', '{count} 台节点', { count })
    : emptyText
})
const observabilityNodeSummary = computed(() => {
  if (assignedNodeSummary.value !== emptyText) return assignedNodeSummary.value
  return t('training_core.jobDetail.timeline.nodeUnassigned', '暂未分配')
})
const runnerKindLabel = computed(() => {
  const kind = String(job.value?.runner_kind || '').trim().toLowerCase()
  if (kind === 'venv') return t('training_core.jobDetail.timeline.runnerVenv', 'Venv')
  if (kind === 'docker') return t('training_core.jobDetail.timeline.runnerDocker', 'Docker')
  return emptyText
})

const lineageText = computed(() => {
  const kind = job.value?.lineage_kind
  if (kind === 'retry') {
    return t(
      'training_core.jobDetail.lineage.retry',
      '历史任务重试，第 {attempt} 次',
      { attempt: Number(job.value?.retry_attempt || 0) },
    )
  }
  if (kind === 'clone') {
    return t(
      'training_core.jobDetail.lineage.clone',
      '克隆自历史任务',
    )
  }
  return t('training_core.jobDetail.lineage.original', '原始提交')
})
const checkpointOptions = computed(() => checkpoints.value.map(item => ({
  value: item.id,
  title: checkpointOptionTitle(item),
})))

const gpuProgress = computed(() => {
  const actual = Number(job.value?.actual_gpu_hours) || 0
  const estimated = Number(job.value?.estimated_gpu_hours) || 1
  return Math.round((actual / estimated) * 100)
})
const exitSummary = computed(() => {
  if (job.value?.exit_code === null || job.value?.exit_code === undefined || job.value?.exit_code === '') return emptyText
  const exitCode = Number(job.value.exit_code)
  if (exitCode === 0) return t('training_core.jobDetail.exit.success', '0（正常结束）')
  if (exitCode === 137) return t('training_core.jobDetail.exit.sigkill', '137（进程被强制终止）')
  if (exitCode === 139) return t('training_core.jobDetail.exit.sigsegv', '139（内存段错误）')
  if (exitCode === 143) return t('training_core.jobDetail.exit.sigterm', '143（收到终止信号）')
  if (exitCode === 126) return t('training_core.jobDetail.exit.permission', '126（无执行权限）')
  if (exitCode === 127) return t('training_core.jobDetail.exit.notFound', '127（命令未找到）')
  return t('training_core.jobDetail.exit.nonzero', '{code}（异常退出）', { code: String(job.value.exit_code) })
})
const showJobFailureSummary = computed(() => Boolean(
  job.value && job.value.state === 'failed',
))
const failureTypeLabel = computed(() => {
  const rawType = String(job.value?.failure_type || '').trim().toLowerCase()
  const labels: Record<string, { key: string; fallback: string }> = {
    process_exit: { key: 'process_exit', fallback: '训练进程异常退出' },
    oom: { key: 'oom', fallback: '内存或显存不足' },
    timeout: { key: 'timeout', fallback: '运行超时' },
    dispatch_prepare_failed: { key: 'dispatch_prepare_failed', fallback: '派发准备失败' },
    dispatch_retry_exhausted: { key: 'dispatch_retry_exhausted', fallback: '派发重试耗尽' },
    disk_quota_unavailable: { key: 'disk_quota_unavailable', fallback: '节点磁盘配额不可用' },
    disk_quota_conflict: { key: 'disk_quota_conflict', fallback: '节点磁盘配额冲突' },
    launch_argument_invalid: { key: 'launch_argument_invalid', fallback: '启动参数无效' },
    isolation_account_unavailable: { key: 'isolation_account_unavailable', fallback: '节点隔离账户不可用' },
    entrypoint_missing: { key: 'entrypoint_missing', fallback: '入口脚本缺失' },
    dependency_missing: { key: 'dependency_missing', fallback: '运行依赖缺失' },
    user_cancelled: { key: 'user_cancelled', fallback: '用户已取消' },
  }
  const matched = labels[rawType]
  if (matched) return t(`training_core.jobDetail.failure.types.${matched.key}`, matched.fallback)
  return t('training_core.jobDetail.failure.title', '任务执行失败')
})
const rawFailureText = computed(() => String(job.value?.failure_reason || '').trim())
const failureSummaryText = computed(() => {
  const reason = rawFailureText.value
  if (!reason) {
    return t(
      'training_core.jobDetail.failure.emptyFallback',
      '未采集到具体错误输出，请查看日志排查（退出码：{exitCode}）。',
      { exitCode: exitSummary.value },
    )
  }
  const lines = reason.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
  const core = [...lines].reverse().find(line => /^(?:[A-Za-z_][\w.]*?(?:Error|Exception|Interrupt|Exit)|Error|Exception):\s*.+/.test(line))
    || lines.at(-1) || reason
  return core.length > 240 ? `${core.slice(0, 240)}…` : core
})
const failureDetailsText = computed(() => rawFailureText.value !== failureSummaryText.value ? rawFailureText.value : '')

const timelineSteps = computed<TimelineStep[]>(() => {
  const currentState = publicExecutionPhase.value
  const order = ['queued', 'scheduling', 'initializing', 'running', 'completed']
  const fallbackPhase = currentState === 'allocating' ? 'scheduling' : currentState === 'dispatching' ? 'initializing' : currentState
  const stage = job.value?.execution_stage || fallbackPhase
  const reached = Math.max(0, order.indexOf(stage))
  const timestamps = job.value?.lifecycle_timestamps
  const queuedDetail = formatTime(timestamps?.queued || job.value?.submitted_at)
  const allocatingDetail = formatTime(timestamps?.scheduling)
  const initializationDetail = formatTime(timestamps?.initializing)
  const authoritativeStart = job.value?.actual_started_at !== undefined
    ? job.value.actual_started_at : reached >= 3 ? job.value?.started_at : null
  const runningDetail = formatTime(timestamps?.running || authoritativeStart)
  const completedDetail = terminalStates.has(currentState)
    ? formatTime(timestamps?.completed || job.value?.finished_at) : emptyText

  return [
    {
      state: 'queued',
      label: t('training_core.jobDetail.steps.queued', '排队'),
      icon: 'mdi-clock-outline',
      detail: queuedDetail,
      reached: true,
    },
    {
      state: 'allocating',
      label: t('training_core.jobDetail.steps.allocating', '调度'),
      icon: 'mdi-cog-outline',
      detail: allocatingDetail,
      reached: reached >= 1,
    },
    {
      state: 'dispatching',
      label: t('training_core.jobDetail.steps.initializing', '初始化'),
      icon: 'mdi-progress-clock',
      detail: initializationDetail,
      reached: reached >= 2,
    },
    {
      state: 'running',
      label: t('training_core.jobDetail.steps.running', '运行'),
      icon: 'mdi-play-circle-outline',
      detail: runningDetail,
      reached: reached >= 3,
    },
    {
      state: 'completed',
      label: visibleExecutionPhase.value === 'artifact_collection_paused'
        ? t('training_core.jobStates.artifactCollectionPaused', '产物收集暂停')
        : currentState === 'finalizing'
        ? t('training_core.jobStates.finalizing', '收尾中')
        : t('training_core.jobDetail.steps.completed', '完成'),
      icon: 'mdi-flag-outline',
      detail: completedDetail,
      reached: currentState === 'completed',
    },
  ]
})


/** 详情页只展示后端解析出的友好标签，不把内部 UUID 当作用户文案。 */
function configuredRef(
  value: string | null | undefined,
  label: string | null | undefined,
  kind: 'environment',
): string {
  if (!String(value || '').trim()) return t('training_core.jobDetail.configuration.notConfigured', '未配置')
  const resolved = String(label || '').trim()
  if (resolved) return resolved
  return t(
    `training_core.jobDetail.configuration.${kind}Fallback`,
    '环境版本',
  )
}

interface DatasetReferenceItem {
  versionId: string
  datasetId: string
  label: string
  tooltip: string
  clickable: boolean
}

const canReadDataset = computed(() => hasPermission('plugin.training-core.dataset.read'))

const datasetItems = computed<DatasetReferenceItem[]>(() => {
  const ids = job.value?.dataset_version_ids || []
  const refs = job.value?.dataset_version_refs || []
  const labels = job.value?.dataset_version_labels || []
  const fallback = t('training_core.jobDetail.configuration.datasetVersionFallback', '数据集版本')
  const refsByVersion = new Map<string, (typeof refs)[number]>()
  for (const item of refs) {
    const key = canonicalUuid(String(item?.version_id || '').trim())
    if (key && !refsByVersion.has(key)) refsByVersion.set(key, item)
  }
  return ids.map((versionId, index) => {
    const matched = refsByVersion.get(canonicalUuid(String(versionId || '').trim()))
    const refItem = matched
    const datasetId = String(refItem?.dataset_id || '').trim()
    const resolved = String(refItem?.label || labels[index] || '').trim()
    const rawVersion = String(refItem?.version || '').trim()
    const isContentHash = Boolean(refItem?.is_content_hash)
    const clickable = Boolean(canReadDataset.value && job.value?.project_id && datasetId && versionId && !refItem?.archived)
    const tooltip = isContentHash
      ? clickable
        ? t('training_core.jobDetail.configuration.datasetContentHashHint', '内容哈希快照（{hash}）· 点击查看对应数据集版本', { hash: rawVersion })
        : t('training_core.jobDetail.configuration.datasetContentHashPlainHint', '内容哈希快照（{hash}）', { hash: rawVersion })
      : clickable
        ? t('training_core.jobDetail.configuration.datasetLinkHint', '点击查看对应数据集版本')
        : ''
    return {
      versionId,
      datasetId,
      label: resolved || fallback,
      tooltip,
      clickable,
    }
  })
})

function openDatasetVersion(item: DatasetReferenceItem): void {
  if (!item.clickable || !job.value?.project_id) return
  void router.push({
    path: `/plugins/training-core/datasets/${encodeURIComponent(item.datasetId)}`,
    query: {
      projectId: String(job.value.project_id),
      tab: 'versions',
      versionId: item.versionId,
    },
  })
}
const environmentNavigationLoading = ref(false)
let environmentNavigation: AbortController | null = null
const canOpenEnvironmentPreset = computed(() => Boolean(
  hasPermission('plugin.training-core.env.read') && job.value?.project_id
  && job.value?.env_preset_id && job.value?.env_preset_version_id && job.value?.env_preset_version_label,
))

async function openEnvironmentPreset(): Promise<void> {
  if (!canOpenEnvironmentPreset.value || environmentNavigationLoading.value || !job.value) return
  const project = String(job.value.project_id)
  const preset = String(job.value.env_preset_id)
  const version = String(job.value.env_preset_version_id)
  const origin = job.value.id
  const controller = new AbortController()
  environmentNavigation = controller
  environmentNavigationLoading.value = true
  const isCurrent = () => environmentNavigation === controller && !controller.signal.aborted
    && job.value?.id === origin && sameUuid(String(job.value?.project_id || ''), project)
    && canOpenEnvironmentPreset.value
  try {
    const pages = await resolveEnvironmentPresetPages(project, preset, version, {
      readPresets: page => apiCall(client => client.get(trainingEndpoints.projects.envPresets(project, {
        page, pageSize: 20,
      }), { signal: controller.signal }), { silent: true }),
      readVersions: page => apiCall(client => client.get(trainingEndpoints.projects.envPresetVersions(project, preset), {
        params: { page, pageSize: 20 }, signal: controller.signal,
      }), { silent: true }),
    }, controller.signal)
    if (!isCurrent()) return
    if (!pages) {
      showWarning(t('training_core.jobDetail.configuration.environmentUnavailable', '环境预设版本不存在或无权访问'))
      return
    }
    await router.push({
      path: `/plugins/training-core/projects/${encodeURIComponent(project)}`,
      query: { tab: 'env-presets', presetId: preset, presetPage: String(pages.presetPage),
        versionId: version, versionPage: String(pages.versionPage) },
    })
  } catch {
    if (isCurrent()) showWarning(t('training_core.jobDetail.configuration.environmentUnavailable', '环境预设版本不存在或无权访问'))
  } finally {
    if (environmentNavigation === controller) {
      environmentNavigationLoading.value = false
      environmentNavigation = null
    }
  }
}
function cancelEnvironmentNavigation(): void {
  environmentNavigation?.abort()
  environmentNavigation = null
  environmentNavigationLoading.value = false
}
watch(() => job.value?.id, cancelEnvironmentNavigation)
onBeforeUnmount(cancelEnvironmentNavigation)

function looksLikeInternalReference(value: string | null | undefined): boolean {
  const raw = String(value || '').trim()
  return /^[0-9a-f]{32}$/i.test(raw) || /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(raw)
}

function submittedViaLabel(value: string | null | undefined): string {
  if (value === 'human') return t('training_core.jobDetail.resources.launchModes.human', '手动提交')
  if (value === 'agent') return t('training_core.jobDetail.resources.launchModes.agent', 'Agent 提交')
  return t('training_core.jobDetail.resources.launchModes.unknown', '系统默认')
}

/**
 * 任务是否卡在派发阶段。
 *
 * `uncertain` 是防止重复启动的保护态：一旦写入就永久禁止自动重放，界面此前
 * 只显示「分配资源中」转圈，用户没有任何退出路径。
 */
const dispatchStalled = computed(() => {
  const state = String(job.value?.state || '')
  if (!['allocating', 'dispatching'].includes(state)) return false
  return Boolean(String(timeline.value?.observability?.dispatch_id || '').trim())
})
const dispatchResetBusy = ref(false)
const dispatchResetError = ref('')
const dispatchResetNotice = ref('')

async function resetDispatch(): Promise<void> {
  const dispatchId = String(timeline.value?.observability?.dispatch_id || '').trim()
  if (!dispatchId || dispatchResetBusy.value) return
  dispatchResetBusy.value = true
  dispatchResetError.value = ''
  dispatchResetNotice.value = ''
  try {
    await apiCall(
      client => client.post(
        trainingEndpoints.queue.dispatchReset(jobId.value),
        { dispatch_id: dispatchId, requeue: true },
      ),
      { silent: true },
    )
    dispatchResetNotice.value = t(
      'training_core.jobDetail.diagnostics.dispatchReset.done',
      '已清除派发缓存并重新排队',
    )
    await load({ reschedule: true })
    await loadTimeline()
  } catch (error) {
    dispatchResetError.value = t(
      'training_core.jobDetail.diagnostics.dispatchReset.failed',
      '重置失败，请稍后重试',
    )
  } finally {
    dispatchResetBusy.value = false
  }
}

function openLogsTab(): void {
  activeTab.value = 'logs'
}

function nonzeroExitSummaryText(rawSummary: string): string {
  const match = rawSummary.match(/exit_code=(-?\d+)/i)
  const rawCode = match?.[1] ?? (job.value?.exit_code !== null && job.value?.exit_code !== undefined ? String(job.value.exit_code) : '')
  const numeric = Number(rawCode)
  if (rawCode && Number.isFinite(numeric)) {
    if (numeric === 137) {
      return t('training_core.jobDetail.diagnostics.nonzero_exit.summarySigkill', '训练进程被系统强制终止（退出码 137，通常因内存超限或收到 SIGKILL 信号）。')
    }
    if (numeric === 139) {
      return t('training_core.jobDetail.diagnostics.nonzero_exit.summarySigsegv', '训练进程发生内存段错误并异常终止（退出码 139，SIGSEGV）。')
    }
    if (numeric === 143) {
      return t('training_core.jobDetail.diagnostics.nonzero_exit.summarySigterm', '训练进程收到终止信号后退出（退出码 143，SIGTERM）。')
    }
    if (numeric === 126) {
      return t('training_core.jobDetail.diagnostics.nonzero_exit.summaryPermission', '启动命令无执行权限（退出码 126，请检查脚本可执行权限）。')
    }
    if (numeric === 127) {
      return t('training_core.jobDetail.diagnostics.nonzero_exit.summaryNotFound', '未找到启动命令或脚本（退出码 127，请检查入口命令路径）。')
    }
    return t('training_core.jobDetail.diagnostics.nonzero_exit.summary', '训练命令未正常完成，进程退出码为 {code}。', { code: numeric })
  }
  return rawSummary || t('training_core.jobDetail.diagnostics.nonzero_exit.summaryFallback', '训练命令在执行过程中报错并退出。')
}

function presentDiagnostic(item: DiagnosticItem): PresentedDiagnostic {
  const code = String(item.code || '').trim()
  const showLogsAction = DIAGNOSTIC_LOG_CODES.has(code)
  const isRunning = job.value?.state === 'running'

  const knownMap: Record<string, { title: string; summary: string; suggestion: string }> = {
    cuda_oom: {
      title: t('training_core.jobDetail.diagnostics.cuda_oom.title', 'GPU 显存不足'),
      summary: t('training_core.jobDetail.diagnostics.cuda_oom.summary', '训练过程中 GPU 显存耗尽（CUDA Out of Memory），导致进程中断。'),
      suggestion: t('training_core.jobDetail.diagnostics.cuda_oom.suggestion', '建议调小批大小（batch size）、开启梯度累积，或更换显存更大的 GPU 后重试。'),
    },
    nccl_timeout: {
      title: t('training_core.jobDetail.diagnostics.nccl_timeout.title', '多卡通信超时'),
      summary: t('training_core.jobDetail.diagnostics.nccl_timeout.summary', '分布式训练节点或 GPU 之间的集合通信（NCCL）响应超时。'),
      suggestion: t('training_core.jobDetail.diagnostics.nccl_timeout.suggestion', '请检查多机网络连接、各节点在线状态及分布式通信环境变量配置。'),
    },
    gpu_xid: {
      title: t('training_core.jobDetail.diagnostics.gpu_xid.title', 'GPU 硬件或驱动异常'),
      summary: t('training_core.jobDetail.diagnostics.gpu_xid.summary', '运行节点上报了 GPU 硬件或驱动错误（Xid）。'),
      suggestion: t('training_core.jobDetail.diagnostics.gpu_xid.suggestion', '请联系管理员检查该节点的 GPU 驱动与硬件状态，必要时更换运行节点后重试。'),
    },
    node_offline: {
      title: t('training_core.jobDetail.diagnostics.node_offline.title', '运行节点离线'),
      summary: t('training_core.jobDetail.diagnostics.node_offline.summary', '任务执行期间所在计算节点与控制面断开连接。'),
      suggestion: t('training_core.jobDetail.diagnostics.node_offline.suggestion', '请检查节点网络与在线状态，待节点恢复或改派其他可用节点后重试。'),
    },
    image_pull_failed: {
      title: t('training_core.jobDetail.diagnostics.image_pull_failed.title', '容器镜像拉取失败'),
      summary: t('training_core.jobDetail.diagnostics.image_pull_failed.summary', '计算节点无法下载该任务所需的运行环境镜像。'),
      suggestion: t('training_core.jobDetail.diagnostics.image_pull_failed.suggestion', '请检查环境预设中的镜像地址、镜像仓库访问凭证及节点网络连接。'),
    },
    pip_install_failed: {
      title: t('training_core.jobDetail.diagnostics.pip_install_failed.title', 'Python 依赖安装失败'),
      summary: t('training_core.jobDetail.diagnostics.pip_install_failed.summary', '启动训练前安装 Python 依赖包时出错。'),
      suggestion: t('training_core.jobDetail.diagnostics.pip_install_failed.suggestion', '请打开「日志」查看报错的依赖包名，检查版本兼容性或改用预构建环境。'),
    },
    dataset_missing: {
      title: t('training_core.jobDetail.diagnostics.dataset_missing.title', '未找到数据集文件'),
      summary: t('training_core.jobDetail.diagnostics.dataset_missing.summary', '训练环境内未能读取到指定的数据集目录或文件。'),
      suggestion: t('training_core.jobDetail.diagnostics.dataset_missing.suggestion', '请检查任务关联的数据集版本是否正确，并核对代码中的数据读取路径。'),
    },
    dataset_not_attached: {
      title: t('training_core.jobDetail.diagnostics.dataset_not_attached.title', '未关联数据集版本'),
      summary: t('training_core.jobDetail.diagnostics.dataset_not_attached.summary', '任务提交时未选择数据集版本，训练脚本找不到输入数据。'),
      suggestion: t('training_core.jobDetail.diagnostics.dataset_not_attached.suggestion', '请返回实验页重新提交任务，并选择有效的数据集版本。'),
    },
    code_not_attached: {
      title: t('training_core.jobDetail.diagnostics.code_not_attached.title', '未找到训练代码'),
      summary: t('training_core.jobDetail.diagnostics.code_not_attached.summary', '任务提交时缺少可用项目代码，运行环境内未找到训练脚本。'),
      suggestion: t('training_core.jobDetail.diagnostics.code_not_attached.suggestion', '请先在项目「代码」页确认代码已提交，再重新提交训练任务。'),
    },
    disk_full: {
      title: t('training_core.jobDetail.diagnostics.disk_full.title', '节点磁盘空间不足'),
      summary: t('training_core.jobDetail.diagnostics.disk_full.summary', '运行节点剩余存储空间不足，无法继续写入文件。'),
      suggestion: t('training_core.jobDetail.diagnostics.disk_full.suggestion', '请清理多余输出文件，或联系管理员扩容节点磁盘空间后重试。'),
    },
    permission_denied: {
      title: t('training_core.jobDetail.diagnostics.permission_denied.title', '文件或资源权限不足'),
      summary: t('training_core.jobDetail.diagnostics.permission_denied.summary', '训练进程访问工作目录、数据集或密钥时被拒绝。'),
      suggestion: t('training_core.jobDetail.diagnostics.permission_denied.suggestion', '请检查工作目录读写权限、运行用户配置及项目密钥与数据集授权。'),
    },
    container_exit: {
      title: t('training_core.jobDetail.diagnostics.container_exit.title', '运行容器或进程异常中断'),
      summary: t('training_core.jobDetail.diagnostics.container_exit.summary', '承载训练任务的容器或进程意外终止。'),
      suggestion: t('training_core.jobDetail.diagnostics.container_exit.suggestion', '请打开「日志」查看退出前的输出内容，确认入口命令与参数无误后重试。'),
    },
    nonzero_exit: {
      title: t('training_core.jobDetail.diagnostics.nonzero_exit.title', '训练进程异常退出'),
      summary: nonzeroExitSummaryText(item.summary),
      suggestion: t('training_core.jobDetail.diagnostics.nonzero_exit.suggestion', '请打开「日志」查看报错详情，检查入口命令、代码逻辑与依赖环境后再重试。'),
    },
    no_logs: {
      title: isRunning
        ? t('training_core.jobDetail.diagnostics.no_logs.titleRunning', '暂未收到训练日志')
        : t('training_core.jobDetail.diagnostics.no_logs.title', '未采集到训练日志'),
      summary: isRunning
        ? t('training_core.jobDetail.diagnostics.no_logs.summaryRunning', '任务正在运行，暂未收到标准输出日志。')
        : t('training_core.jobDetail.diagnostics.no_logs.summary', '任务结束时未收到任何标准输出或错误日志。'),
      suggestion: t('training_core.jobDetail.diagnostics.no_logs.suggestion', '若使用 Python 脚本训练，建议开启无缓冲输出（如 python -u），并检查启动命令是否有日志输出。'),
    },
    logs_incomplete: {
      title: t('training_core.jobDetail.diagnostics.logs_incomplete.title', '训练日志尾部未完整保存'),
      summary: t('training_core.jobDetail.diagnostics.logs_incomplete.summary', '任务结束时日志存储持续不可用，最后一段输出可能缺失；任务状态与资源结算不受影响。'),
      suggestion: t('training_core.jobDetail.diagnostics.logs_incomplete.suggestion', '如排障需要完整输出，请确认对象存储已恢复后重新运行任务。'),
    },
  }

  if (code === 'timeout') {
    const durationMatch = item.summary.match(/(\d+)/)
    const maxRuntime = Number(job.value?.max_runtime_seconds || 0)
    const runtimeSeconds = durationMatch ? Number(durationMatch[1]) : maxRuntime
    return {
      raw: item,
      title: t('training_core.jobDetail.diagnostics.timeout.title', '达到最大运行时长限制'),
      summary: maxRuntime > 0
        ? t('training_core.jobDetail.diagnostics.timeout.summary', '任务已运行 {duration}，达到设定的时长上限（{limit}）。', {
          duration: formatDuration(runtimeSeconds),
          limit: formatDuration(maxRuntime),
        })
        : item.summary,
      suggestion: t('training_core.jobDetail.diagnostics.timeout.suggestion', '如需延长训练时间，可在右上角「更多操作 → 克隆」中调大最大运行时长后重新提交。'),
      showLogsAction: false,
    }
  }

  if (code === 'runner_cleanup_failed') {
    const cleanSummary = item.summary && !item.summary.includes('Runner cleanup 未完成')
      ? item.summary
      : t('training_core.jobDetail.diagnostics.runner_cleanup_failed.summary', '任务结束后未能彻底回收节点上的容器、进程或临时工作目录。')
    return {
      raw: item,
      title: t('training_core.jobDetail.diagnostics.runner_cleanup_failed.title', '运行环境清理未完成'),
      summary: cleanSummary,
      suggestion: t('training_core.jobDetail.diagnostics.runner_cleanup_failed.suggestion', '请项目管理员确认节点容器与进程状态后，点击「重新清理」或手动回收残留资源。'),
      showLogsAction: false,
    }
  }

  const mapped = knownMap[code]
  if (mapped) {
    return {
      raw: item,
      title: mapped.title,
      summary: mapped.summary,
      suggestion: mapped.suggestion,
      showLogsAction,
    }
  }

  return {
    raw: item,
    title: item.title || t('training_core.jobDetail.diagnostics.fallbackTitle', '运行异常提示'),
    summary: item.summary.replace(/exit_code=(-?\d+)/gi, (_m, c) => t('training_core.jobDetail.timeline.exitCodeNote', '退出码 {code}', { code: c })),
    suggestion: item.suggestion || '',
    showLogsAction,
  }
}

const presentedDiagnostics = computed<PresentedDiagnostic[]>(() =>
  (timeline.value?.diagnostics || []).map(item => presentDiagnostic(item)),
)

const TECHNICAL_EVENT_TYPES = new Set([
  'training.job.reliable_log.committed',
  'training.job.guarded_artifact.write_intent',
  'training.job.guarded_platform_log.committed',
  'training.job.guarded_platform_log.write_intent',
  'training.job.guarded_archive.write_intent',
  'training.job.guarded_object.tombstone',
  'training.job.storage_cleanup_requested',
  'runner.exec.log_chunk',
])
const BASE_PHASE_ORDER: Record<string, number> = {
  submit: 0,
  queue: 1,
  initializing: 2,
  run: 3,
  settle: 4,
  stop: 5,
}
function hasTimelineFailure(item: TimelineItem): boolean {
  return ['error', 'failed', 'warning', 'critical', 'cancelled', 'preempted'].includes(item.status)
    || timelineErrorText(item) !== emptyText
}
function isRoutineTechnicalEvent(item: TimelineItem): boolean {
  return TECHNICAL_EVENT_TYPES.has(String(item.event_type || '')) && !hasTimelineFailure(item)
}
const legacyTechnicalItems = computed(() => (timeline.value?.timeline || []).filter(item => isRoutineTechnicalEvent(item) && !(item.phase === 'log' && !item.audit_event_id)))
const serverTechnicalCount = computed<number | null>(() => {
  const value = timeline.value?.observability?.technical_event_count
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null
})
const technicalEventCount = computed(() => serverTechnicalCount.value ?? legacyTechnicalItems.value.length)
const combinedTimelineItems = computed(() => {
  const items = new Map<string, { row: TimelineItem; order: number }>()
  let sequence = 0
  for (const row of [...olderTimelineItems.value, ...(timeline.value?.timeline || [])]) {
    const key = row.audit_event_id ? `event:${row.audit_event_id}` : `base:${row.phase}:${row.started_at}`
    if (!items.has(key)) items.set(key, { row, order: sequence++ })
    else items.set(key, { row, order: items.get(key)!.order })
  }
  return [...items.values()].sort((a, b) => {
    const left = Date.parse(a.row.started_at || ''), right = Date.parse(b.row.started_at || '')
    if (Number.isFinite(left) !== Number.isFinite(right)) return Number.isFinite(left) ? -1 : 1
    if (Number.isFinite(left) && Number.isFinite(right) && left !== right) return left - right
    const aBase = !a.row.event_type ? BASE_PHASE_ORDER[String(a.row.phase || '')] : undefined
    const bBase = !b.row.event_type ? BASE_PHASE_ORDER[String(b.row.phase || '')] : undefined
    if (aBase !== undefined && bBase !== undefined && aBase !== bBase) return aBase - bBase
    if (aBase !== undefined && bBase === undefined) return -1
    if (aBase === undefined && bBase !== undefined) return 1
    return a.order - b.order
  }).map(entry => entry.row)
})
const visibleTimelineItems = computed<TimelineItem[]>(() => {
  const rawItems = combinedTimelineItems.value
  const hasBaseSubmit = rawItems.some(item => item.phase === 'submit' && !item.event_type)
  const hasBaseSettle = rawItems.some(item => item.phase === 'settle' && !item.event_type)
  return rawItems.filter(item => {
    if (item.phase === 'log' || item.event_type === 'runner.exec.log_chunk') return hasTimelineFailure(item)
    if (hasBaseSubmit && item.event_type === 'training.job.submitted' && !hasTimelineFailure(item)) return false
    if (hasBaseSettle && item.event_type === 'training.job.settled' && !hasTimelineFailure(item)) return false
    if (isRoutineTechnicalEvent(item)) return false
    return true
  })
})
const timelinePageCount = computed(() => Math.max(1, Math.ceil(visibleTimelineItems.value.length / TIMELINE_PAGE_SIZE)))
const pagedTimelineItems = computed(() => visibleTimelineItems.value.slice((timelinePage.value - 1) * TIMELINE_PAGE_SIZE, timelinePage.value * TIMELINE_PAGE_SIZE))
watch(timelinePageCount, count => { timelinePage.value = Math.min(timelinePage.value, count) })
const hasOlderTimeline = computed(() => olderTimelinePage.value === null ? timeline.value?.timeline_has_more === true : olderTimelineHasMore.value)
function resetOlderTimeline(): void {
  olderTimelineGeneration++
  olderTimelineController?.abort()
  olderTimelineController = null
  olderTimelineItems.value = []
  olderTimelinePage.value = null
  olderTimelineHasMore.value = false
  olderTimelineLoading.value = false
  olderTimelineError.value = false
  timelinePage.value = 1
}
async function loadOlderTimeline(): Promise<void> {
  if (!hasOlderTimeline.value || olderTimelineLoading.value || !jobId.value) return
  const id = jobId.value, page = (olderTimelinePage.value ?? timeline.value?.timeline_page ?? 1) + 1
  const limit = timeline.value?.timeline_limit ?? 100
  const generation = ++olderTimelineGeneration
  const controller = new AbortController()
  olderTimelineController = controller
  olderTimelineLoading.value = true
  olderTimelineError.value = false
  try {
    const response = await apiCall<JobTimelineResponse>(client => client.get<JobTimelineResponse>(
      trainingEndpoints.jobs.timeline(id, { view: 'timeline', page, limit }), { signal: controller.signal }
    ), { silent: true })
    if (controller.signal.aborted || generation !== olderTimelineGeneration || jobId.value !== id) return
    if (!response || response.job_id !== id || response.timeline_page !== page || response.timeline_limit !== limit
      || !Array.isArray(response.timeline) || typeof response.timeline_has_more !== 'boolean') throw new Error('Invalid timeline page')
    olderTimelineItems.value = [...olderTimelineItems.value, ...response.timeline]
    olderTimelinePage.value = page
    olderTimelineHasMore.value = response.timeline_has_more
    timelinePage.value = 1
  } catch (error: unknown) {
    if (controller.signal.aborted || generation !== olderTimelineGeneration || jobId.value !== id) return
    if ([401, 403, 404].includes(trainingApiErrorStatus(error) || 0)) { olderTimelineItems.value = [] }
    olderTimelineError.value = true
  } finally {
    if (generation === olderTimelineGeneration) { olderTimelineLoading.value = false; olderTimelineController = null }
  }
}
const technicalPageCount = computed(() => Math.max(1, Math.ceil((serverTechnicalCount.value === null ? legacyTechnicalItems.value.length : technicalTotal.value) / TECHNICAL_PAGE_SIZE)))
const technicalRows = computed(() => serverTechnicalCount.value === null
  ? legacyTechnicalItems.value.slice((technicalPage.value - 1) * TECHNICAL_PAGE_SIZE, technicalPage.value * TECHNICAL_PAGE_SIZE)
  : technicalEvents.value)

function resetTechnicalEvents(): void {
  technicalGeneration++
  technicalController?.abort()
  technicalController = null
  technicalExpanded.value = false
  technicalEvents.value = []
  technicalTotal.value = 0
  technicalPage.value = 1
  technicalRequestedPage.value = 1
  technicalLoading.value = false
  technicalError.value = false
}

function toggleTechnicalEvents(): void {
  if (technicalExpanded.value) { resetTechnicalEvents(); return }
  technicalExpanded.value = true
  void loadTechnicalPage(1)
}
async function loadTechnicalPage(page: number): Promise<void> {
  if (!technicalExpanded.value || !jobId.value || !Number.isSafeInteger(page) || page < 1) return
  if (serverTechnicalCount.value === null) { technicalPage.value = page; return }
  const id = jobId.value, generation = ++technicalGeneration
  technicalController?.abort()
  const controller = new AbortController()
  technicalController = controller
  technicalRequestedPage.value = page
  technicalLoading.value = true
  technicalError.value = false
  try {
    const data = await apiCall<TechnicalTimelineResponse>(client => client.get<TechnicalTimelineResponse>(
      trainingEndpoints.jobs.timeline(id, { view: 'events', page, limit: TECHNICAL_PAGE_SIZE }), { signal: controller.signal }
    ), { silent: true })
    if (controller.signal.aborted || generation !== technicalGeneration || jobId.value !== id || !technicalExpanded.value) return
    if (!data || data.job_id !== id || data.page !== page || data.limit !== TECHNICAL_PAGE_SIZE || !Array.isArray(data.events)
      || data.events.length > TECHNICAL_PAGE_SIZE || !Number.isSafeInteger(data.total) || data.total < 0 || typeof data.has_more !== 'boolean') throw new Error('Invalid technical timeline')
    technicalEvents.value = data.events
    technicalPage.value = page
    technicalTotal.value = data.total
  } catch (error: unknown) {
    if (controller.signal.aborted || generation !== technicalGeneration || jobId.value !== id) return
    if ([401, 403, 404].includes(trainingApiErrorStatus(error) || 0)) {
      technicalEvents.value = []
      technicalTotal.value = 0
    }
    technicalError.value = true
  } finally {
    if (generation === technicalGeneration) { technicalLoading.value = false; technicalController = null }
  }
}

/** 判断诊断是否支持从 UI 触发受审批保护的 cleanup 重放。 */
function canReplayCleanup(item: DiagnosticItem): boolean {
  return canAdminProject.value && item.code === 'runner_cleanup_failed' && !item.resolved_at
}

/** 将后端 ISO 时间转为浏览器当前语言环境下的短日期时间。 */
function formatTime(val: string | null | undefined, precise = false): string {
  if (!val) return emptyText
  try {
    const d = new Date(val)
    if (isNaN(d.getTime())) return val
    return d.toLocaleString(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', ...(precise ? { second: '2-digit' } : {}) })
  } catch { return val }
}


function formatTimelineTime(val: string | null | undefined): string { return formatTime(val, true) }

/** 将秒数转成人类可读持续时间，并通过 i18n 提供单位文案。 */
function formatDuration(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') return emptyText
  const seconds = Number(value)
  if (!Number.isFinite(seconds)) return emptyText
  if (seconds < 60) {
    return t(
      'training_core.jobDetail.duration.seconds',
      '{seconds} 秒',
      { seconds: Math.max(0, Math.round(seconds)) },
    )
  }
  const minutes = Math.floor(seconds / 60)
  const rest = Math.round(seconds % 60)
  if (minutes < 60) {
    return rest
      ? t('training_core.jobDetail.duration.minutesSeconds', '{minutes} 分 {seconds} 秒', { minutes, seconds: rest })
      : t('training_core.jobDetail.duration.minutes', '{minutes} 分', { minutes })
  }
  const hours = Math.floor(minutes / 60)
  const min = minutes % 60
  return min
    ? t('training_core.jobDetail.duration.hoursMinutes', '{hours} 小时 {minutes} 分', { hours, minutes: min })
    : t('training_core.jobDetail.duration.hours', '{hours} 小时', { hours })
}



/** 生成 checkpoint 恢复选择器标题。 */
function checkpointOptionTitle(item: CheckpointItem): string {
  const prefix = item.is_best ? 'best · ' : item.is_latest ? 'latest · ' : ''
  const step = item.display_step !== undefined ? item.display_step : Number(item.step) > 0 ? item.step : null
  const path = item.artifact?.metadata?.logical_path || item.artifact?.name || item.artifact?.object_key || ''
  const file = path.split('/').at(-1) || ''
  const label = item.step_source === 'filename' || step === null
    ? file || t('training_core.jobDetail.checkpoints.stepUnknown', '训练未报告 Step')
    : `step ${step}`
  const metric = item.metric_name
    ? ` · ${item.metric_name}=${item.metric_value ?? ''}`
    : ''
  return `${prefix}${label}${metric}`
}

/** 将诊断严重级别映射到 Vuetify Alert 类型。 */
function diagnosticType(severity: string): 'error' | 'warning' | 'info' | 'success' {
  if (severity === 'critical') return 'error'
  if (severity === 'error') return 'error'
  if (severity === 'warning') return 'warning'
  if (severity === 'info') return 'info'
  return 'warning'
}

/** 判断时间线条目是否为瞬时时间点事件（无需重复展示结束时间与 0 秒耗时）。 */
function isInstantTimelineItem(item: TimelineItem): boolean {
  if (item.phase === 'submit' || Boolean(item.event_type)) {
    const sameMoment = Boolean(item.started_at && item.ended_at && item.started_at === item.ended_at)
    const zeroDuration = item.duration_seconds === 0 || item.duration_seconds === '0'
    return sameMoment || zeroDuration
  }
  return false
}

/** 格式化时间线条目的结束时间。 */
function formatTimelineEndTime(item: TimelineItem): string {
  if (isInstantTimelineItem(item)) return emptyText
  return formatTimelineTime(item.ended_at)
}

/** 格式化时间线条目的阶段耗时，消除瞬时事件“0 秒”与极短阶段读感异常。 */
function formatTimelineDuration(item: TimelineItem): string {
  if (isInstantTimelineItem(item)) return emptyText
  if (item.duration_seconds === null || item.duration_seconds === undefined || item.duration_seconds === '') return emptyText
  const seconds = Number(item.duration_seconds)
  if (!Number.isFinite(seconds)) return emptyText
  if (seconds === 0 && item.started_at && item.ended_at) {
    return t('training_core.jobDetail.duration.lessThanOneSecond', '< 1 秒')
  }
  return formatDuration(seconds)
}

/** 本地化任务时间线阶段标签，兼容新旧持久化记录并替换原始状态枚举。 */
function timelineLabel(item: TimelineItem): string {
  const phase = String(item.phase || '').trim()
  if (!item.event_type) {
    if (phase === 'submit') return t('training_core.jobDetail.timeline.phases.submit', '任务提交')
    if (phase === 'queue') return t('training_core.jobDetail.timeline.phases.queue', '排队等待')
    if (phase === 'initializing') return t('training_core.jobDetail.timeline.phases.initializing', '环境初始化')
    if (phase === 'run') return t('training_core.jobDetail.timeline.phases.run', '训练运行')
    if (phase === 'settle') return t('training_core.jobDetail.timeline.phases.settle', '资源核算')
    if (phase === 'stop') {
      return job.value?.state === 'failed'
        ? t('training_core.jobDetail.timeline.phases.terminated', '异常终止')
        : t('training_core.jobDetail.timeline.phases.stop', '任务结束')
    }
  }
  const rawLabel = String(item.label || '').trim()
  const legacyMap: Record<string, string> = {
    '入队/等待': t('training_core.jobDetail.timeline.phases.queue', '排队等待'),
    '提交': t('training_core.jobDetail.timeline.phases.submit', '任务提交'),
    '运行': t('training_core.jobDetail.timeline.phases.run', '训练运行'),
    '结算': t('training_core.jobDetail.timeline.phases.settle', '资源核算'),
    '停止': job.value?.state === 'failed'
      ? t('training_core.jobDetail.timeline.phases.terminated', '异常终止')
      : t('training_core.jobDetail.timeline.phases.stop', '任务结束'),
    '清理/归档': t('training_core.jobDetail.timeline.eventsMap.archiveCompleted', '归档清理'),
    '清理重放': t('training_core.jobDetail.timeline.eventsMap.cleanupReplayRequested', '重新清理请求'),
    '分配': t('training_core.jobDetail.timeline.eventsMap.gpuAllocated', '分配计算资源'),
    '派发': t('training_core.jobDetail.timeline.eventsMap.jobDispatched', '派发至节点'),
  }
  if (Object.prototype.hasOwnProperty.call(legacyMap, rawLabel)) return legacyMap[rawLabel]
  const stateChangeMatch = rawLabel.match(/^(?:状态变更为|状态更新：)\s*(.+)$/)
  if (stateChangeMatch) {
    return t('training_core.jobDetail.timeline.stateTransition', '状态更新：{state}', {
      state: localizeRawStateTokens(stateChangeMatch[1].trim()),
    })
  }
  if (!rawLabel || rawLabel === '运行事件' || isRawEventIdentifier(rawLabel)) {
    if (item.event_type) {
      const label = timelineEventLabel(item.event_type)
      if (label === t('training_core.jobDetail.timeline.eventsMap.unknown', '运行事件') && hasTimelineFailure(item)) {
        return t('training_core.jobDetail.timeline.eventsMap.unknownFailure', '异常事件')
      }
      return label
    }
    return localizeRawStateTokens(phase || emptyText)
  }
  return localizeRawStateTokens(rawLabel)
}

/** 本地化时间线条目中的触发来源，隐藏内部服务组件标识。 */
function timelineActorLabel(item: TimelineItem): string {
  const kind = classifyTimelineActor(item.actor)
  if (kind === 'none') return emptyText
  if (kind === 'user') return String(item.actor || '').trim() || emptyText
  if (kind === 'scheduler') return t('training_core.jobDetail.timeline.actors.scheduler', '资源调度器')
  if (kind === 'runner') return t('training_core.jobDetail.timeline.actors.runner', '运行环境')
  if (kind === 'agent') return t('training_core.jobDetail.timeline.actors.agent', 'Agent')
  return t('training_core.jobDetail.timeline.actors.system', '系统服务')
}

/** 本地化时间线条目中的异常或补充说明，消除 exit_code=1 等机器拼接。 */
function timelineErrorText(item: TimelineItem): string {
  return humanizeTimelineError(item.error_code, item.error_summary, {
    emptyText,
    formatExitCode: code => t('training_core.jobDetail.timeline.exitCodeNote', '退出码 {code}', { code }),
  })
}

/** 本地化任务时间线事件类型，避免直接展示 training.job.* 原始事件名。 */
function timelineEventLabel(eventType: string | null | undefined): string {
  const labels: Record<string, string> = {
    'training.job.submitted': t('training_core.jobDetail.timeline.eventsMap.submitted', '任务提交'),
    'training.job.state_changed': t('training_core.jobDetail.timeline.eventsMap.stateChanged', '任务状态变更'),
    'training.job.cancelled': t('training_core.jobDetail.timeline.eventsMap.cancelled', '任务取消'),
    'training.job.cancel_requested': t('training_core.jobDetail.timeline.eventsMap.cancelRequested', '已请求取消任务'),
    'training.job.cancel_cleanup_pending': t('training_core.jobDetail.timeline.eventsMap.cancelCleanupPending', '等待确认取消后的资源清理'),
    'training.job.cancel_cleanup_confirmed': t('training_core.jobDetail.timeline.eventsMap.cancelCleanupConfirmed', '已确认取消后的资源清理'),
    'training.job.auto_retry_created': t('training_core.jobDetail.timeline.eventsMap.autoRetryCreated', '已安排自动重试'),
    'training.job.auto_retry_exhausted': t('training_core.jobDetail.timeline.eventsMap.autoRetryExhausted', '自动重试次数已用尽'),
    'training.job.archived': t('training_core.jobDetail.timeline.eventsMap.archived', '已从实验列表移除'),
    'training.job.deleted': t('training_core.jobDetail.timeline.eventsMap.deleted', '任务已删除'),
    'training.job.settled': t('training_core.jobDetail.timeline.eventsMap.settled', '资源核算完成'),
    'training.archive.completed': t('training_core.jobDetail.timeline.eventsMap.archiveCompleted', '归档清理'),
    'training.archive.pending': t('training_core.jobDetail.timeline.eventsMap.archivePending', '等待归档'),
    'runner.exec.log_chunk': t('training_core.jobDetail.timeline.eventsMap.logChunk', '日志采集'),
    'training.job.reliable_log.committed': t('training_core.jobDetail.timeline.eventsMap.reliableLogCommitted', '训练日志已保存'),
    'training.job.guarded_artifact.write_intent': t('training_core.jobDetail.timeline.eventsMap.artifactWriteIntent', '产出物写入请求'),
    'training.job.guarded_platform_log.committed': t('training_core.jobDetail.timeline.eventsMap.platformLogCommitted', '平台日志已保存'),
    'training.job.guarded_platform_log.write_intent': t('training_core.jobDetail.timeline.eventsMap.platformLogWriteIntent', '平台日志写入请求'),
    'training.job.guarded_archive.write_intent': t('training_core.jobDetail.timeline.eventsMap.archiveWriteIntent', '归档写入请求'),
    'training.job.guarded_object.tombstone': t('training_core.jobDetail.timeline.eventsMap.guardedObjectTombstone', '对象存储回收标记'),
    'training.job.storage_cleanup_requested': t('training_core.jobDetail.timeline.eventsMap.storageCleanupRequested', '存储清理请求'),
    'training.job.reliable_exit.recorded': t('training_core.jobStates.finalizing', '收尾中'),
    'training.job.reliable_exit.compute_released': t('training_core.jobDetail.timeline.eventsMap.computeReleased', '计算资源已释放'),
    'training.job.dispatch_identity': t('training_core.jobDetail.timeline.eventsMap.dispatchIdentity', '确认派发身份'),
    'training.job.dispatch_ledger.v1': t('training_core.jobDetail.timeline.eventsMap.dispatchLedger', '派发记录'),
    'training.job.dispatch_committed.v3': t('training_core.jobDetail.timeline.eventsMap.dispatchCommitted', '派发已确认'),
    'training.observed.scheduler.job.completed': t('training_core.jobDetail.timeline.eventsMap.schedulerJobCompleted', '调度任务结束'),
    'training.observed.scheduler.job.failed': t('training_core.jobDetail.timeline.eventsMap.schedulerJobFailed', '调度任务失败'),
    'training.observed.scheduler.job.cancel_requested': t('training_core.jobDetail.timeline.eventsMap.schedulerCancelRequested', '调度收到取消请求'),
    'training.job.diagnosis.resolved': t('training_core.jobDetail.timeline.eventsMap.diagnosisResolved', '诊断已处理'),
    'training.job.cleanup.replay.requested': t('training_core.jobDetail.timeline.eventsMap.cleanupReplayRequested', '重新清理请求'),
  }
  const key = String(eventType || '')
  if (Object.prototype.hasOwnProperty.call(labels, key)) return labels[key]
  if (key.startsWith('training.observed.scheduler.gpu.allocated')) {
    return t('training_core.jobDetail.timeline.eventsMap.gpuAllocated', '分配计算资源')
  }
  if (key.startsWith('training.observed.scheduler.job.dispatched')) {
    return t('training_core.jobDetail.timeline.eventsMap.jobDispatched', '派发至节点')
  }
  if (key.startsWith('training.observed.runner.exec.state_changed')) {
    return t('training_core.jobDetail.timeline.eventsMap.runnerStateChanged', '运行环境状态变更')
  }
  if (key.startsWith('training.observed.runner.cleanup.completed')) {
    return t('training_core.jobDetail.timeline.eventsMap.runnerCleanupCompleted', '环境清理完成')
  }
  if (key.startsWith('training.observed.runner.cleanup.failed')) {
    return t('training_core.jobDetail.timeline.eventsMap.runnerCleanupFailed', '环境清理失败')
  }
  return key ? t('training_core.jobDetail.timeline.eventsMap.unknown', '运行事件') : emptyText
}

/** 格式化 GPU·小时数值，避免展示后端六位小数。 */
function formatGpuHours(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return emptyText
  const n = Number(value)
  if (Number.isNaN(n)) return String(value)
  return n.toFixed(2)
}

/** 本地化时间线状态枚举。 */
function timelineStatusLabel(status: string | null | undefined, technical = false): string {
  const key = String(status || '')
  const labels: Record<string, string> = {
    completed: t('training_core.jobDetail.timeline.statuses.completed', '已完成'),
    running: t('training_core.jobDetail.timeline.statuses.running', '运行中'),
    pending: technical ? t('training_core.jobDetail.timeline.statuses.recordPending', '待处理') : t('training_core.jobDetail.timeline.statuses.pending', '待核算'),
    recorded: t('training_core.jobDetail.timeline.statuses.recorded', '已记录'),
    error: t('training_core.jobDetail.timeline.statuses.error', '异常'),
    warning: t('training_core.jobDetail.timeline.statuses.warning', '警告'),
    critical: t('training_core.jobDetail.timeline.statuses.critical', '严重'),
    cancelled: t('training_core.jobDetail.timeline.statuses.cancelled', '已取消'),
    preempted: t('training_core.jobDetail.timeline.statuses.preempted', '被抢占'),
    failed: t('training_core.jobDetail.timeline.statuses.failed', '失败'),
  }
  return Object.prototype.hasOwnProperty.call(labels, key) ? labels[key] : localizeRawStateTokens(key || emptyText)
}

/** 返回时间线状态芯片颜色。 */
function timelineStatusColor(status: string | null | undefined): string {
  const key = String(status || '')
  if (key === 'completed') return 'success'
  if (key === 'running') return 'primary'
  if (key === 'error' || key === 'failed' || key === 'critical') return 'error'
  if (key === 'cancelled' || key === 'preempted' || key === 'warning') return 'warning'
  return 'grey'
}

function modelStatusColor(value: string | null | undefined): string {
  const key = String(value || 'draft')
  if (key === 'published' || key === 'approved') return 'success'
  if (key === 'pending_approval') return 'warning'
  if (key === 'rejected') return 'error'
  return 'grey'
}

function approvalStateColor(value: string | null | undefined): string {
  const key = String(value || 'not_required')
  if (key === 'approved') return 'success'
  if (key === 'pending') return 'warning'
  if (key === 'rejected') return 'error'
  return 'grey'
}




function modelStatusLabel(value: string | null | undefined): string {
  const key = String(value || 'draft')
  const labels: Record<string, string> = {
    draft: '草稿', pending_approval: '待审批', approved: '已批准',
    published: '已发布', rejected: '已拒绝', archived: '已归档',
  }
  return labels[key]
    ? t(`training_core.jobDetail.models.statuses.${key}`, labels[key])
    : t('training_core.jobDetail.models.statuses.unknown', '未知状态')
}

function approvalStateLabel(value: string | null | undefined): string {
  const key = String(value || 'not_required')
  const labels: Record<string, string> = {
    not_required: '无需审批', pending: '待审批', approved: '已批准', rejected: '已拒绝',
  }
  return labels[key]
    ? t(`training_core.jobDetail.models.approvalStates.${key}`, labels[key])
    : t('training_core.jobDetail.models.approvalStates.unknown', '审批状态')
}

/** 替换可见文本里的任务状态枚举，保留非枚举原文。 */
function localizeRawStateTokens(text: string): string {
  const labels: Record<string, string> = {
    queued: t('training_core.jobStates.queued', '排队中'),
    pending_approval: t('training_core.jobStates.pendingApproval', '等待审批'),
    pending_approval_unavailable: t('training_core.jobStates.pendingApprovalUnavailable', '审批不可用'),
    blocked_no_runner: t('training_core.jobStates.blockedNoRunner', '无可用 runner'),
    allocating: t('training_core.jobStates.allocating', '分配资源中'),
    scheduled: t('training_core.jobStates.scheduled', '已调度'),
    dispatching: t('training_core.jobStates.dispatching', '派发中'),
    running: t('training_core.jobStates.running', '运行中'),
    completed: t('training_core.jobStates.completed', '已完成'),
    failed: t('training_core.jobStates.failed', '失败'),
    cancelled: t('training_core.jobStates.cancelled', '已取消'),
    preempted: t('training_core.jobStates.preempted', '被抢占'),
    deleted: t('training_core.jobStates.deleted', '已删除'),
  }
  return Object.entries(labels).reduce((result, [raw, label]) => result.replaceAll(raw, label), text)
}

let activeLoadController: AbortController | null = null
let relatedContextController: AbortController | null = null
let activeRelatedController: AbortController | null = null

/** 中止页面不可见、卸载或路由切换时尚未完成的详情读取。 */
let sseTimelineController: AbortController | null = null
let sseArtifactController: AbortController | null = null

function abortSseRefreshes(): void {
  sseTimelineController?.abort()
  sseTimelineController = null
  sseArtifactController?.abort()
  sseArtifactController = null
}

function abortActiveLoad(): void {
  activeLoadController?.abort()
  activeLoadController = null
  relatedContextController?.abort()
  relatedContextController = null
  activeRelatedController?.abort()
  activeRelatedController = null
  abortSseRefreshes()
}

const jobStreamActive = computed(() =>
  Boolean(jobId.value && job.value && !terminalStates.has(job.value.state)),
)

function onJobTelemetryUpdate(kind: JobTelemetryKind): void {
  if (!jobId.value) return
  if (kind === 'state') {
    void load({ reschedule: true })
  } else if (activeLoadController !== null) {
    // The in-flight detail refresh will update its visible related surface.
    return
  } else if (kind === 'timeline') {
    if (activeTab.value !== 'overview' && activeTab.value !== 'timeline') return
    sseTimelineController?.abort()
    const controller = new AbortController()
    sseTimelineController = controller
    void loadTimeline(controller.signal).finally(() => {
      if (sseTimelineController === controller) sseTimelineController = null
    })
  } else if (kind === 'artifact') {
    if (activeTab.value === 'artifacts' && canReadArtifacts.value) {
      sseArtifactController?.abort()
      const controller = new AbortController()
      sseArtifactController = controller
      void loadArtifactResults(controller.signal).finally(() => {
        if (sseArtifactController === controller) sseArtifactController = null
      })
    } else if (activeTab.value === 'checkpoints' && canReadArtifacts.value) {
      sseArtifactController?.abort()
      const controller = new AbortController()
      sseArtifactController = controller
      void loadCheckpointResults(controller.signal).finally(() => {
        if (sseArtifactController === controller) sseArtifactController = null
      })
    } else if (activeTab.value === 'models' && canReadModels.value) {
      sseArtifactController?.abort()
      const controller = new AbortController()
      sseArtifactController = controller
      void loadModelResults(controller.signal).finally(() => {
        if (sseArtifactController === controller) sseArtifactController = null
      })
    }
  }
}

const jobTelemetryStream = useJobTelemetryStream(
  jobId,
  jobStreamActive,
  ['state', 'timeline', 'artifact'],
  onJobTelemetryUpdate,
)

let fallbackPollScheduled = false

const {
  cancel: cancelPolling,
  refreshNow: refreshJobNow,
  restart: restartPolling,
  schedule: schedulePolling,
} = useTrainingPolling(
  () => {
    fallbackPollScheduled = false
    return load({ reschedule: true })
  },
  {
    baseDelayMs: 10_000,
    maxDelayMs: 10_000,
    onInactive: () => {
      fallbackPollScheduled = false
      abortActiveLoad()
    },
  },
)

function clearScheduledReload(): void {
  fallbackPollScheduled = false
  cancelPolling()
}

function restartJobPolling(): void {
  fallbackPollScheduled = false
  restartPolling()
}

function scheduleReload(shouldPoll = false): void {
  const connected = jobTelemetryStream.status.value === 'open'
  fallbackPollScheduled = shouldPoll && !connected
  // State changes that do not emit an outbox event (including artifact
  // pause/resume) remain discoverable, without the old 10-second polling.
  schedulePolling(shouldPoll, connected ? 30_000 : undefined)
}

watch([jobTelemetryStream.status, pageLoading], ([nextStatus, isLoading]) => {
  if (nextStatus === 'open' && jobStreamActive.value) {
    scheduleReload(true)
  } else if (
    jobStreamActive.value &&
    !fallbackPollScheduled &&
    !isLoading &&
    (nextStatus === 'failed' || nextStatus === 'reconnecting')
  ) {
    scheduleReload(true)
  }
})

/** 加载任务详情，并在任务未终态时安排下一次轻量刷新。 */
async function load(options: LoadOptions = {}): Promise<void> {
  if (!jobId.value) return
  const initialLoad = job.value === null
  const previousState = job.value?.state
  activeLoadController?.abort()
  const controller = new AbortController()
  activeLoadController = controller
  if (initialLoad) pageLoading.value = true
  pageError.value = ''
  pageErrorRetryable.value = false
  try {
    const resp = await apiCall<TrainingJobDetailItem>(
      c => c.get<TrainingJobDetailItem>(trainingEndpoints.jobs.detail(jobId.value), { signal: controller.signal }),
      { silent: true },
    )
    if (controller.signal.aborted || activeLoadController !== controller) return
    if (!resp) {
      if (initialLoad) {
        pageError.value = t('training_core.jobDetail.loadFailed', '训练任务加载失败，请稍后重试')
        pageErrorRetryable.value = true
      }
      if (options.reschedule) scheduleReload(true)
      else clearScheduledReload()
      return
    }
    job.value = resp
    if (initialLoad) pageLoading.value = false
    const terminal = terminalStates.has(resp.state)
    // 状态刷新不能被产物、时间线或其他标签页的慢请求阻塞。
    if (terminal) clearScheduledReload()
    else scheduleReload(true)
    refreshRelated(resp, initialLoad || (terminal && previousState !== resp.state) || !options.reschedule)
  } catch (error: unknown) {
    if (controller.signal.aborted || activeLoadController !== controller) return
    const status = trainingApiErrorStatus(error)
    if (status === 403 || status === 404 || job.value === null) {
      clearJobData()
      pageError.value = status === 403
        ? t('training_core.jobDetail.accessDenied', '你没有权限查看该训练任务')
        : status === 404
          ? t('training_core.jobDetail.notFound', '训练任务不存在或已被移除')
          : t('training_core.jobDetail.loadFailed', '训练任务加载失败，请稍后重试')
      pageErrorRetryable.value = status !== 403 && status !== 404
      clearScheduledReload()
    } else if (options.reschedule) {
      scheduleReload(true)
    }
  } finally {
    if (activeLoadController === controller) {
      activeLoadController = null
      if (initialLoad) pageLoading.value = false
    }
  }
}


/** 次要读模型严格按当前标签页懒加载，切换标签时主动取消上一个标签页的过期请求。 */
function refreshRelated(jobItem: TrainingJobDetailItem, full = false): void {
  if (full) {
    // 若任务详情接口已返回项目/实验名称，则跳过冗余面包屑请求；仅缺失时补拉。
    const hasProjectName = Boolean((jobItem as any).project_name)
    const hasExperimentName = Boolean((jobItem as any).experiment_name)
    if (hasProjectName) projectName.value = String((jobItem as any).project_name).trim()
    if (hasExperimentName) experimentName.value = String((jobItem as any).experiment_name).trim()
    relatedContextController?.abort()
    if (!hasProjectName || !hasExperimentName) {
      relatedContextController = new AbortController()
      void loadRelatedContext(jobItem, relatedContextController.signal)
    }
  }

  const tab = activeTab.value
  if (!['overview', 'timeline', 'artifacts', 'checkpoints', 'models'].includes(tab)) {
    activeRelatedController?.abort()
    activeRelatedController = null
    return
  }

  // 切换标签页或全量刷新时始终取消旧的在途次要请求，避免旧标签慢请求阻塞或丢弃新标签加载。
  activeRelatedController?.abort()
  const controller = new AbortController()
  activeRelatedController = controller
  const requests: Promise<void>[] = []
  if (tab === 'overview' || tab === 'timeline') {
    requests.push(loadTimeline(controller.signal))
  } else if (tab === 'artifacts' && canReadArtifacts.value) {
    requests.push(loadArtifactResults(controller.signal))
  } else if (tab === 'checkpoints' && canReadArtifacts.value) {
    requests.push(loadCheckpointResults(controller.signal))
  } else if (tab === 'models' && canReadModels.value) {
    requests.push(loadModelResults(controller.signal))
  }
  void Promise.allSettled(requests).finally(() => {
    if (activeRelatedController === controller) activeRelatedController = null
  })
}

function clearJobData(): void {
  abortSseRefreshes()
  activeRelatedController?.abort()
  activeRelatedController = null
  job.value = null
  projectName.value = ''
  experimentName.value = ''
  artifactResults.reset()
  checkpointResults.reset()
  modelResults.reset()
  timelineRead.reset()
  resetOlderTimeline()
  resetTechnicalEvents()
  linkedRunController?.abort()
  linkedRunController = null
  linkedRunSerial += 1
  linkedRunId.value = ''
  linkedRunLoading.value = false
  linkedRunError.value = false
  jobMetricCoverage.value = {complete: false, entries: []}
  runMetricCoverage.value = {complete: false, entries: []}
}

async function loadLinkedRun(): Promise<void> {
  if (!canReadTracking.value || !job.value?.project_id || !job.value?.id) return
  const jobIdentifier = job.value.id
  const projectIdentifier = job.value.project_id
  const experimentIdentifier = job.value.experiment_id
  linkedRunController?.abort()
  const controller = new AbortController()
  linkedRunController = controller
  const serial = ++linkedRunSerial
  const current = () => serial === linkedRunSerial && !controller.signal.aborted && canReadTracking.value
    && sameUuid(job.value?.id || '', jobIdentifier) && sameUuid(job.value?.project_id || '', projectIdentifier)
    && sameUuid(job.value?.experiment_id || '', experimentIdentifier)
  linkedRunLoading.value = true
  linkedRunError.value = false
  try {
    const resp = await apiCall<unknown>(
      c => c.get<unknown>(
        trainingEndpoints.tracking.runs(projectIdentifier, { job_id: jobIdentifier, limit: 1 }),
        { signal: controller.signal },
      ),
      { silent: true },
    )
    if (!current()) return
    if (!resp || typeof resp !== 'object' || !Array.isArray((resp as {list?: unknown}).list)) throw new Error('Invalid linked run response')
    const list = (resp as {list: unknown[]}).list
    const row = list[0]
    let nextRunId = ''
    if (list.length > 0) {
      if (list.length !== 1 || !row || typeof row !== 'object') throw new Error('Invalid linked run page')
      const linked = row as Record<string, unknown>
      if (typeof linked.id !== 'string' || !linked.id || typeof linked.job_id !== 'string' || !sameUuid(linked.job_id, jobIdentifier)
        || typeof linked.project_id !== 'string' || !sameUuid(linked.project_id, projectIdentifier)
        || typeof linked.experiment_id !== 'string' || !sameUuid(linked.experiment_id, experimentIdentifier)) throw new Error('Linked run scope mismatch')
      nextRunId = linked.id
    }
    if (nextRunId !== linkedRunId.value) {
      runMetricCoverage.value = {complete: false, entries: []}
    }
    linkedRunId.value = nextRunId
  } catch {
    if (!current()) return
    linkedRunId.value = ''
    runMetricCoverage.value = {complete: false, entries: []}
    linkedRunError.value = true
  } finally {
    if (serial === linkedRunSerial) {
      linkedRunLoading.value = false
      if (linkedRunController === controller) linkedRunController = null
    }
  }
}

/** 读取面包屑所需的项目/实验名称；关联读取失败不影响任务详情本身。 */
async function loadRelatedContext(jobItem: TrainingJobDetailItem, signal?: AbortSignal): Promise<void> {
  const existingProjectName = String((jobItem as any).project_name || '').trim()
  const existingExperimentName = String((jobItem as any).experiment_name || '').trim()
  const projectRequest = existingProjectName
    ? Promise.resolve<RelatedProjectSummary | null>({ id: jobItem.project_id, name: existingProjectName })
    : apiCall<RelatedProjectSummary>(
        c => c.get<RelatedProjectSummary>(trainingEndpoints.projects.detail(jobItem.project_id), { signal }),
        { silent: true },
      ).catch(() => null)
  const experimentRequest = existingExperimentName
    ? Promise.resolve<RelatedExperimentSummary | null>({ id: jobItem.experiment_id, project_id: jobItem.project_id, name: existingExperimentName })
    : apiCall<RelatedExperimentSummary>(
        c => c.get<RelatedExperimentSummary>(trainingEndpoints.experiments.detail(jobItem.experiment_id), { signal }),
        { silent: true },
      ).catch(() => null)
  const [project, experiment] = await Promise.all([projectRequest, experimentRequest])
  if (signal?.aborted || jobItem.id !== jobId.value) return
  projectName.value = project?.name?.trim() || ''
  experimentName.value = experiment?.name?.trim() || ''
}

/** 重新读取初次加载失败的任务详情，不改变当前路由或提交新的任务。 */
async function retryPage(): Promise<void> {
  if (!pageErrorRetryable.value || pageRetrying.value) return
  pageRetrying.value = true
  try {
    await load()
  } finally {
    pageRetrying.value = false
  }
}

function resetJobPage(): void {
  clearScheduledReload()
  abortActiveLoad()
  clearJobData()
  pageError.value = ''
  pageLoading.value = true
}

/** 拉取产出物、checkpoint 与模型版本列表。 */
async function loadArtifacts(signal?: AbortSignal): Promise<void> {
  if (!jobId.value) return
  const requests: Promise<void>[] = []
  if (canReadArtifacts.value) {
    requests.push(loadArtifactResults(signal), loadCheckpointResults(signal))
  } else {
    artifactResults.reset()
    checkpointResults.reset()
  }
  if (canReadModels.value) {
    requests.push(loadModelResults(signal))
  } else {
    modelResults.reset()
  }
  await Promise.all(requests)
}

function loadArtifactResults(signal?: AbortSignal): Promise<void> {
  const currentJobId = jobId.value
  return artifactResults.load(() => apiCall<ListResponse<ArtifactItem>>(
    c => c.get<ListResponse<ArtifactItem>>(trainingEndpoints.jobs.artifacts(currentJobId), { signal }),
    { silent: true },
  ), signal)
}

function loadCheckpointResults(signal?: AbortSignal): Promise<void> {
  const currentJobId = jobId.value
  return checkpointResults.load(() => apiCall<ListResponse<CheckpointItem>>(
    c => c.get<ListResponse<CheckpointItem>>(trainingEndpoints.jobs.checkpoints(currentJobId), { signal }),
    { silent: true },
  ), signal)
}

function loadModelResults(signal?: AbortSignal): Promise<void> {
  const currentJobId = jobId.value
  return modelResults.load(() => apiCall<ListResponse<ModelVersionItem>>(
    c => c.get<ListResponse<ModelVersionItem>>(trainingEndpoints.jobs.modelVersions(currentJobId), { signal }),
    { silent: true },
  ), signal)
}

function resultListError(section: 'artifacts' | 'checkpoints' | 'models'): string {
  const access = { artifacts: artifactResults, checkpoints: checkpointResults, models: modelResults }[section].accessError.value
  if (access) return t(`training_core.jobDetail.results.${access === 'denied' ? 'accessDenied' : 'notFound'}`)
  return t(`training_core.jobDetail.${section}.loadFailed`)
}

async function retryResultList(section: 'artifacts' | 'checkpoints' | 'models'): Promise<void> {
  if (!jobId.value) return
  activeRelatedController?.abort()
  const controller = new AbortController()
  activeRelatedController = controller
  try {
    if (section === 'artifacts' && canReadArtifacts.value && !artifactLoading.value) await loadArtifactResults(controller.signal)
    if (section === 'checkpoints' && canReadArtifacts.value && !checkpointLoading.value) await loadCheckpointResults(controller.signal)
    if (section === 'models' && canReadModels.value && !modelLoading.value) await loadModelResults(controller.signal)
  } finally {
    if (activeRelatedController === controller) activeRelatedController = null
  }
}

/** 加载任务审计时间线和故障诊断读模型。 */
async function loadTimeline(signal?: AbortSignal): Promise<void> {
  if (!jobId.value) return
  return timelineRead.load(() => apiCall<JobTimelineResponse>(
      c => c.get<JobTimelineResponse>(trainingEndpoints.jobs.timeline(jobId.value), { signal }),
      { silent: true },
    ), signal)
}

async function retryTimeline(): Promise<void> {
  if (!job.value || timelineLoading.value) return
  activeRelatedController?.abort()
  const controller = new AbortController()
  activeRelatedController = controller
  try {
    await loadTimeline(controller.signal)
  } finally {
    if (activeRelatedController === controller) activeRelatedController = null
  }
}

/** 手动标记一个故障诊断已处理；实际修复动作仍需单独审批执行。 */
async function onResolveDiagnosis(item: DiagnosticItem, displayTitle?: string): Promise<void> {
  if (!canAdminProject.value || !jobId.value || !item.code) return
  if (resolvingDiagnosisCode.value || replayingCleanupCode.value) return
  resolvingDiagnosisCode.value = item.code
  try {
    const confirmed = await confirm(
      t('training_core.common.confirmAction', '确认操作'),
      t(
        'training_core.jobDetail.confirm.resolveDiagnosis',
        '确认将诊断「{title}」标记为已处理？此操作不会自动清理容器、进程或文件。',
        { title: displayTitle || item.title || item.code },
      ),
    )
    if (!confirmed) return
    await apiCall(c => c.post(trainingEndpoints.jobs.resolveDiagnosis(jobId.value, item.code), {
      idempotency_key: `ui-diagnosis-resolve-${jobId.value}-${item.code}`,
      resolution_note: 'ui-manual-resolve',
    }))
    showSuccess(t('training_core.jobDetail.messages.diagnosisResolved', '诊断已标记为已处理'))
    await loadTimeline()
  } finally {
    resolvingDiagnosisCode.value = ''
  }
}

/** 对 cleanup failed 诊断发起审批门控的 Runner 清理重放。 */
async function onReplayCleanup(item: DiagnosticItem): Promise<void> {
  if (!canAdminProject.value || !jobId.value || !item.code) return
  if (resolvingDiagnosisCode.value || replayingCleanupCode.value) return
  replayingCleanupCode.value = item.code
  try {
    const confirmed = await confirm(
      t('training_core.common.confirmAction', '确认操作'),
      t(
        'training_core.jobDetail.confirm.replayCleanup',
        '确认请求重放 Runner 清理？审批通过后将再次清理容器、进程或工作目录。',
      ),
    )
    if (!confirmed) return
    const resp = await apiCall<CleanupReplayResponse>(
      c => c.post<CleanupReplayResponse>(trainingEndpoints.jobs.replayCleanupDiagnosis(jobId.value, item.code), {
        idempotency_key: `ui-cleanup-replay-${jobId.value}-${item.code}`,
        reason: 'ui-cleanup-replay',
      }),
    )
    if (resp?.state === 'pending_approval') {
      showInfo(t('training_core.jobDetail.messages.cleanupReplayPending', '清理重放已提交审批'))
    } else if (resp?.state === 'pending_approval_unavailable') {
      showWarning(t('training_core.jobDetail.messages.cleanupReplayApprovalUnavailable', '审批服务暂不可用，已保持诊断待处理'))
    } else if (resp?.replayed) {
      showSuccess(t('training_core.jobDetail.messages.cleanupReplayRequested', '已请求 Runner 重放清理'))
    } else {
      showSuccess(t('training_core.jobDetail.messages.cleanupReplayRecorded', '清理重放请求已记录'))
    }
    await loadTimeline()
  } finally {
    replayingCleanupCode.value = ''
  }
}

/** 从路由查询参数恢复用户当前查看的详情标签页。 */
function routeTab(): string {
  const raw = route.query.tab
  const value = Array.isArray(raw) ? raw[0] : raw
  const requested = String(value || '')
  if ((requested === 'artifacts' || requested === 'checkpoints') && !canReadArtifacts.value) return 'overview'
  if (requested === 'models' && !canReadModels.value) return 'overview'
  if (requested === 'metrics' && !canReadTracking.value) return 'overview'
  return ['overview', 'logs', 'resources', 'metrics', 'timeline', 'artifacts', 'checkpoints', 'models'].includes(requested) ? requested : 'overview'
}

onMounted(() => {
  scheduleReload(true)
  refreshJobNow()
})
watch(() => route.path, (n, o) => {
  if (n === o) return
  resetJobPage()
  restartJobPolling()
})
watch(() => route.query.tab, () => {
  activeTab.value = routeTab()
})
watch(activeTab, value => {
  abortSseRefreshes()
  if (value !== 'timeline') { resetTechnicalEvents(); resetOlderTimeline() }
  if (value !== 'metrics') {
    linkedRunController?.abort()
    linkedRunController = null
  }
  if (job.value) refreshRelated(job.value)
  if (value === 'metrics' && job.value?.project_id && !linkedRunId.value && !linkedRunLoading.value) {
    void loadLinkedRun()
  }
  if (value === routeTab()) return
  const query = { ...route.query }
  if (value === 'overview') delete query.tab
  else query.tab = value
  void router.push({ query, hash: route.hash })
})
watch(cloneDialog, opened => {
  if (opened && job.value && canReadArtifacts.value && checkpoints.value.length === 0 && !checkpointLoading.value) {
    void loadCheckpointResults()
  }
})
watch(canReadTracking, allowed => {
  if (!allowed) {
    linkedRunController?.abort()
    linkedRunController = null
    linkedRunSerial++
    linkedRunId.value = ''
    linkedRunLoading.value = false
    linkedRunError.value = false
    jobMetricCoverage.value = {complete: false, entries: []}
    runMetricCoverage.value = {complete: false, entries: []}
    if (activeTab.value === 'metrics') activeTab.value = 'overview'
  } else if (activeTab.value === 'metrics' && job.value?.project_id) void loadLinkedRun()
}, {flush: 'sync'})
watch(() => job.value?.id, id => {
  if (id && activeTab.value === 'metrics' && !linkedRunId.value && !linkedRunLoading.value) {
    void loadLinkedRun()
  }
})
</script>

<style scoped>
.training-job-detail {
  padding-top: 18px;
  padding-bottom: 32px;
}

.training-job-detail__breadcrumbs {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
  margin-bottom: 12px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 13px;
}

.training-job-detail__crumb-link {
  border: 0;
  padding: 2px 4px;
  margin: -2px -4px;
  border-radius: 4px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font: inherit;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-job-detail__crumb-link:hover {
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.training-job-detail__crumb-link:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.training-job-detail__crumb-sep {
  color: rgba(var(--v-theme-on-surface), 0.36);
  flex-shrink: 0;
}

.training-job-detail__crumb-text,
.training-job-detail__crumb-current {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-job-detail__crumb-current {
  color: rgba(var(--v-theme-on-surface), 0.88);
  font-weight: 500;
}

.training-job-detail__lifecycle {
  padding: 16px 20px 18px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.training-job-detail__tabs {
  --v-tabs-height: 40px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16);
}

.training-job-detail__tabs :deep(.v-tab) {
  height: 40px !important;
  min-height: 40px !important;
  border-radius: 0 !important;
  border-bottom: 2px solid transparent;
  color: rgba(var(--v-theme-on-surface), 0.68);
  text-transform: none;
  font-weight: 500;
  letter-spacing: 0;
  min-width: 0;
  padding-inline: 14px;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-job-detail__tabs :deep(.v-tab:hover) {
  color: rgb(var(--v-theme-on-surface));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 18%, transparent);
}

.training-job-detail__tabs :deep(.v-tab--selected) {
  color: rgb(var(--v-theme-primary));
  border-bottom-color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.training-job-detail__tabs :deep(.v-tab--selected .v-btn__overlay) {
  opacity: 0;
}

.training-job-detail :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: 8px;
}

.training-job-detail__table-frame {
  min-width: 0;
  max-width: 100%;
  overflow-x: auto;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
}

.training-job-detail__table-frame .training-job-detail__results-table {
  border: 0 !important;
  border-radius: 0 !important;
}

.training-job-detail__results-table :deep(.v-table__wrapper) {
  overflow-x: auto;
}

.training-job-detail__results-table :deep(thead th) {
  white-space: nowrap;
  height: 40px !important;
  padding: 10px 16px !important;
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.7);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16) !important;
}

.training-job-detail__results-table :deep(tbody td) {
  padding: 11px 16px !important;
  font-size: 0.875rem;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.1) !important;
}

.training-job-detail__results-table :deep(tbody tr:last-child td) {
  border-bottom: none !important;
}

.training-job-detail__results-table :deep(tbody tr:hover td) {
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 14%, transparent);
}

.training-job-detail__results-table--models :deep(table) {
  min-width: 460px;
}

.training-job-detail__results-table--timeline :deep(table) {
  min-width: 560px;
}

.training-job-detail__results-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 36px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  color: rgba(var(--v-theme-on-surface), 0.62);
  background: rgb(var(--v-theme-surface));
  font-size: 0.875rem;
  text-align: center;
}

.training-job-detail__failure-details { margin-top: 10px; }
.training-job-detail__failure-details summary { width: fit-content; cursor: pointer; text-decoration: underline; text-underline-offset: 0.14em; font-size: 0.8125rem; }
.training-job-detail__failure-details summary:focus-visible { outline: 2px solid currentColor; outline-offset: 3px; }
.training-job-detail__failure-details pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 280px; overflow: auto; margin-top: 10px; padding: 10px; border: 1px solid currentColor; border-radius: var(--sm-radius, 8px); font-size: 0.75rem; }
.training-job-detail__failure-collapse, .training-job-detail__failure-details[open] .training-job-detail__failure-expand { display: none; }
.training-job-detail__failure-details[open] .training-job-detail__failure-collapse { display: inline; }

.training-job-detail__dataset-list {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
}

.training-job-detail__reference-link {
  color: rgb(var(--v-theme-primary));
  text-align: start;
  text-decoration: underline;
  text-underline-offset: 0.14em;
  overflow-wrap: anywhere;
}

.training-job-detail__reference-link:disabled {
  cursor: wait;
  opacity: 0.65;
}

.training-job-detail__metrics-card {
  display: flex;
  flex-direction: column;
  gap: 20px;
  min-height: 240px;
  padding: 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.training-job-detail__metrics-section--divided {
  padding-block-start: 20px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-job-detail__metrics-card :deep(.run-metric-panel__empty) {
  min-height: 200px;
}

.training-job-detail__empty-icon {
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 50%;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.56);
}

.training-job-detail__overview-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 340px);
  gap: 16px;
  align-items: start;
}

.training-job-detail__overview-grid,
.training-job-detail :deep(.v-window),
.training-job-detail :deep(.v-window-item),
.training-job-detail :deep(.v-window__container) {
  overflow: visible;
  min-width: 0;
  max-width: 100%;
}

.training-job-detail,
.training-job-detail__timeline {
  min-width: 0;
  max-width: 100%;
}

/* 派发卡住提示：说明文字与操作在同一行，窄屏自动换行。 */
.training-job-detail__dispatch-stall {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.training-job-detail__overview-main,
.training-job-detail__overview-side {
  display: grid;
  gap: 16px;
  min-width: 0;
}

.training-job-detail__surface-card > :deep(.v-divider) {
  margin: 0;
}

.training-job-detail__surface-card {
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18)) !important;
  border-radius: var(--sm-radius, 8px) !important;
  overflow: hidden;
}

.training-job-detail__card-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 46px;
  padding: 10px 18px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  font-size: 0.9375rem;
  font-weight: 600;
}

.training-job-detail__card-heading--compact {
  min-height: 42px;
  padding: 8px 16px;
  font-size: 0.875rem;
}

.training-job-detail__card-heading-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.training-job-detail__card-heading-icon {
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.training-job-detail__config-list,
.training-job-detail__side-list {
  margin: 0;
}

.training-job-detail__config-row {
  display: grid;
  grid-template-columns: minmax(128px, 168px) minmax(0, 1fr);
  gap: 16px;
  align-items: center;
  min-height: 40px;
  padding: 9px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-job-detail__config-row:hover {
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 10%, transparent);
}

.training-job-detail__config-row:last-child {
  border-bottom: 0;
}

.training-job-detail__config-row dt,
.training-job-detail__config-row dd,
.training-job-detail__side-list dt,
.training-job-detail__side-list dd {
  min-width: 0;
  margin: 0;
  overflow-wrap: anywhere;
}

.training-job-detail__config-row dt {
  display: flex;
  align-items: center;
  gap: 9px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.875rem;
}

.training-job-detail__config-row dd {
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.875rem;
}

.training-job-detail__config-row--command {
  align-items: center;
}

.training-job-detail__code-ref {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.training-job-detail__sha-chip,
.training-job-detail__path-code {
  display: inline-block;
  padding: 2px 7px;
  border-radius: 5px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 34%, transparent);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 0.78rem;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.9);
}

.training-job-detail__command-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 8px 5px 10px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: 6px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 24%, transparent);
}

.training-job-detail__command {
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 0.8125rem;
  white-space: pre-wrap;
  word-break: break-word;
}

.training-job-detail__mono {
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-variant-numeric: tabular-nums;
}

.training-job-detail__muted {
  color: rgba(var(--v-theme-on-surface), 0.45) !important;
}

.training-job-detail__network-details {
  padding: 12px 18px;
  border-top: 1px solid rgba(var(--v-border-color), 0.14);
  font-size: 0.8125rem;
}

.training-job-detail__network-summary {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  font-weight: 500;
  color: rgba(var(--v-theme-on-surface), 0.82);
}

.training-job-detail__network-links {
  color: rgba(var(--v-theme-on-surface), 0.72);
  line-height: 1.6;
}

.training-job-detail__side-list {
  display: grid;
  gap: 0;
}

.training-job-detail__side-list > div {
  display: grid;
  grid-template-columns: minmax(96px, 1fr) minmax(0, 1.4fr);
  gap: 12px;
  align-items: center;
  min-height: 36px;
  padding: 6px 0;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-job-detail__side-list > div:last-child {
  border-bottom: 0;
}

.training-job-detail__side-list dt {
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 0.8125rem;
}

.training-job-detail__side-list dd {
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.8125rem;
  text-align: right;
}

.training-job-detail__usage {
  display: grid;
  gap: 7px;
  margin-top: 8px;
}

.training-job-detail__usage-card {
  margin-top: 14px;
  padding: 12px 14px;
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 18%, rgb(var(--v-theme-surface)));
}

.training-job-detail__usage-title {
  font-size: 0.8125rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.86);
  margin: 0;
}

.training-job-detail__obs-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 20px;
  padding: 8px 14px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 18%, rgb(var(--v-theme-surface)));
  font-size: 0.8125rem;
}

.training-job-detail__obs-item {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.training-job-detail__obs-item + .training-job-detail__obs-item {
  padding-inline-start: 20px;
  border-inline-start: 1px solid rgba(var(--v-border-color), 0.14);
}

.training-job-detail__obs-label {
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.training-job-detail__obs-value {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.training-job-detail__obs-link {
  height: 24px !important;
  min-height: 24px !important;
  padding-inline: 6px !important;
  font-size: 0.78rem;
  text-transform: none;
}

.training-job-detail__nowrap {
  white-space: nowrap;
}

.training-job-detail__table-heading {
  border-bottom: 1px solid rgba(var(--v-border-color), 0.14);
}

.training-job-detail__output-list {
  background: transparent !important;
}

.training-job-detail__output-item + .training-job-detail__output-item {
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-job-detail__clone-form {
  display: grid;
  gap: 10px;
}

.training-job-detail__diagnostic-card :deep(.v-alert__prepend) {
  margin-top: 2px;
}

.training-job-detail__diagnostic-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  width: 100%;
}

.training-job-detail__diagnostic-heading {
  font-size: 0.95rem;
  font-weight: 600;
  line-height: 1.4;
}

.training-job-detail__diagnostic-summary {
  margin-top: 4px;
  font-size: 0.875rem;
  line-height: 1.55;
  color: rgba(var(--v-theme-on-surface), 0.9);
}

.training-job-detail__diagnostic-suggestion {
  margin-top: 6px;
  font-size: 0.8125rem;
  line-height: 1.5;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.training-job-detail__diagnostic-primary-btn {
  font-weight: 500;
  letter-spacing: 0;
}

.training-job-detail__resolve-btn {
  border-color: rgba(var(--v-theme-on-surface), 0.18) !important;
  color: rgba(var(--v-theme-on-surface), 0.78) !important;
  background: color-mix(in srgb, rgb(var(--v-theme-surface)) 78%, transparent) !important;
}

.training-job-detail__resolve-btn:hover {
  border-color: rgba(var(--v-theme-on-surface), 0.3) !important;
  background: rgb(var(--v-theme-surface)) !important;
}

@media (max-width: 600px) {
  .training-job-detail {
    padding: 12px 12px 24px;
  }

  .training-job-detail__breadcrumbs {
    margin-bottom: 10px;
    font-size: 12px;
  }

  .training-job-detail__lifecycle {
    padding: 10px 8px 12px;
    overflow-x: auto;
  }

  .training-job-detail__overview-grid {
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
  }

  .training-job-detail__overview-main,
  .training-job-detail__overview-side {
    gap: 12px;
  }

  .training-job-detail__card-heading {
    min-height: 48px;
    padding: 12px 14px;
  }

  .training-job-detail__config-row {
    grid-template-columns: 112px minmax(0, 1fr);
    gap: 10px;
    padding: 11px 14px;
  }

  .training-job-detail__config-row dt,
  .training-job-detail__config-row dd {
    font-size: 13px;
  }

  .training-job-detail__overview-side > .v-card :deep(.v-card-text) {
    padding: 12px 14px;
  }

  .training-job-detail__side-list > div {
    min-height: 42px;
  }

  .training-job-detail__diagnostic-title {
    align-items: flex-start;
    flex-direction: column;
  }

  .training-job-detail__obs-item + .training-job-detail__obs-item {
    padding-inline-start: 0;
    border-inline-start: 0;
  }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}

@media (min-width: 600px) and (max-width: 959px) {
  .training-job-detail__overview-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .training-job-detail__side-list > div {
    min-height: 38px;
  }
}

.training-job-detail__env-list { margin: 0; padding: 0; list-style: none; display: grid; gap: 4px; overflow-wrap: anywhere; }
.training-job-detail__env-list li { min-width: 0; }
</style>
