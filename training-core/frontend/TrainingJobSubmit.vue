<template>
  <v-container fluid class="training-job-submit">
    <header class="training-job-submit__header">
      <v-btn
        class="training-job-submit__back-btn"
        icon="mdi-arrow-left"
        color="default"
        variant="text"
        density="comfortable"
        rounded="lg"
        size="small"
        :aria-label="t('training_core.common.actions.back', '返回')"
        :title="t('training_core.common.actions.back', '返回')"
        @click="goBack()"
      />
      <div class="training-job-submit__heading">
        <nav class="training-job-submit__breadcrumb" :aria-label="t('training_core.jobSubmit.breadcrumbAriaLabel', '训练任务提交路径')">
          <template v-for="(item, index) in breadcrumbItems" :key="`${item.label}-${index}`">
            <v-icon
              v-if="index > 0"
              icon="mdi-chevron-right"
              size="14"
              class="training-job-submit__breadcrumb-separator"
              aria-hidden="true"
            />
            <button
              v-if="item.to"
              type="button"
              class="training-job-submit__crumb-link"
              @click="router.push(item.to)"
            >
              {{ item.label }}
            </button>
            <span v-else :class="{ 'training-job-submit__breadcrumb-current': index === breadcrumbItems.length - 1 }">{{ item.label }}</span>
          </template>
        </nav>
        <h1 class="training-job-submit__title">{{ t('training_core.jobSubmit.title', '提交训练任务') }}</h1>
      </div>
    </header>

    <v-card v-if="sourceReady && !sourceDetailsOpen" variant="outlined" class="training-job-submit__selection-rail mb-4">
      <v-card-text class="training-job-submit__selection-rail-body">
        <div class="training-job-submit__selection-item" :class="{ 'training-job-submit__selection-item--ready': Boolean(form.envPresetVersionId) }">
          <v-icon :icon="form.envPresetVersionId ? 'mdi-check-circle' : 'mdi-circle-outline'" />
          <span>{{ t('training_core.jobSubmit.selection.environment', '环境') }}</span><strong>{{ selectedEnvironmentLabel }}</strong>
          <v-btn
            type="button"
            class="training-job-submit__selection-edit"
            size="small"
            variant="text"
            append-icon="mdi-chevron-right"
            :aria-label="t('training_core.jobSubmit.selection.editEnvironment', '修改环境')"
            @click="focusSection('training-job-submit-runtime-source')"
          >{{ t('training_core.jobSubmit.selection.edit', '修改') }}</v-btn>
        </div>
        <div class="training-job-submit__selection-item" :class="{ 'training-job-submit__selection-item--ready': form.selectedDatasetVersionIds.length > 0 }">
          <v-icon :icon="form.selectedDatasetVersionIds.length ? 'mdi-check-circle' : 'mdi-circle-outline'" />
          <span>{{ t('training_core.jobSubmit.selection.datasets', '数据集') }}</span><strong>{{ datasetSelectionLabel }}</strong>
          <v-btn
            type="button"
            class="training-job-submit__selection-edit"
            size="small"
            variant="text"
            append-icon="mdi-chevron-right"
            :aria-label="t('training_core.jobSubmit.selection.editDatasets', '修改数据集')"
            @click="focusSection('training-job-submit-runtime-source')"
          >{{ t('training_core.jobSubmit.selection.edit', '修改') }}</v-btn>
        </div>
      </v-card-text>
    </v-card>

    <v-alert v-if="dependencyBlocker" type="warning" density="compact" variant="tonal" class="mb-4">
      {{ dependencyBlocker }}
      <v-btn variant="text" :loading="loadingVersions" @click="refreshDependencies">
        {{ t('training_core.jobSubmit.refreshDependencies', '刷新依赖状态') }}
      </v-btn>
    </v-alert>
    <v-alert v-if="submitError" type="error" density="compact" variant="tonal" class="mb-4">
      {{ submitError }}
    </v-alert>
    <v-alert v-if="datasetPrefillError" data-test="dataset-version-prefill-error" type="warning" density="compact" variant="tonal" class="mb-4">
      {{ datasetPrefillError }}
    </v-alert>
    <v-alert v-if="referenceLoadError" data-test="reference-load-error" type="warning" density="compact" variant="tonal" class="mb-4">
      <div class="d-flex align-center justify-space-between flex-wrap ga-3">
        <span>{{ referenceLoadError }}</span>
        <v-btn
          v-if="!referencePermissionDenied"
          variant="text"
          color="warning"
          :loading="retryingReferences"
          @click="retryReferences"
        >
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>

    <v-form class="training-job-submit__form" @submit.prevent="submit">
      <div class="training-job-submit__content">
        <div class="training-job-submit__configuration">
          <v-card data-help-id="training.job.submit.resources" variant="outlined" class="training-job-submit__card training-job-submit__resource-card mb-4">
            <v-card-title class="training-job-submit__section-title">
              <v-icon icon="mdi-memory" />
              <div>
                <div>{{ t('training_core.jobSubmit.sections.resourceSelection', '选择资源') }}</div>
              </div>
            </v-card-title>
            <v-card-text>
              <v-skeleton-loader
                v-if="loadingCapacity && !clusterCapacity.total_gpus && !clusterCapacity.cpu_nodes && !clusterCapacity.by_node.length"
                type="chip@3, list-item-two-line"
                data-test="job-submit-resource-skeleton"
              />
              <JobResourceSelector v-else v-model="resourceSelection" :capacity="clusterCapacity" :loading="loadingCapacity" :resource-error="resourceError" />
              <v-text-field v-model="storageGib" class="mt-4" name="storage_gib" type="number" min="1" step="1"
                :label="t('training_core.storageLabel', '存储空间（GiB）')" :placeholder="t('training_core.storageHint', '默认 20 GiB（不含数据集）')"
                variant="outlined" density="comfortable" hide-details="auto" />
            </v-card-text>
          </v-card>

          <TrainingCodeSource
            v-if="projectId"
            :project-id="projectId"
            @update:git-source="gitCodeSelection = $event"
            :disabled="submitting"
            @busy="codeSelectionBusy = $event"
            class="mb-4"
          />
          <v-card variant="outlined" class="training-job-submit__card training-job-submit__run-config-card mb-4">
            <v-card-title class="training-job-submit__section-title">
              <v-icon icon="mdi-console-line" />
              <div>
                <div>{{ t('training_core.jobSubmit.sections.runConfig', '运行配置') }}</div>
              </div>
            </v-card-title>
            <v-card-text>
              <v-row align="start">
                <v-col cols="12">
                  <v-text-field
                    v-model="form.name"
                    density="comfortable"
                    variant="outlined"
                    hide-details="auto"
                    maxlength="200"
                    counter="200"
                    :label="t('training_core.jobSubmit.fields.jobName', '任务名称（可选）')"
                    :placeholder="t('training_core.jobSubmit.fields.jobNamePlaceholder', '留空自动生成')"
                    :disabled="submitting"
                  />
                </v-col>
                <v-col cols="12">
                  <div class="training-job-submit__entrypoint-header">
                    <span class="text-subtitle-2">{{ t('training_core.jobSubmit.fields.entrypoint', '入口命令') }} <span v-if="!selectedProfileId" class="text-error" aria-hidden="true">*</span></span>
                    <div v-if="!selectedProfileId" class="training-job-submit__entrypoint-presets">
                      <v-chip
                        v-for="preset in entrypointPresets"
                        :key="preset.label"
                        size="x-small"
                        variant="outlined"
                        rounded="lg"
                        class="training-job-submit__entrypoint-chip"
                        @click="form.entrypoint = preset.command"
                      >{{ preset.label }}</v-chip>
                    </div>
                  </div>
                  <JobEntrypointEditor
                    v-model="form.entrypoint"
                    class="training-job-submit__entrypoint-editor"
                    :read-only="Boolean(selectedProfileId) || submitting"
                    :references="selectedDatasetPlaceholders"
                    :error-messages="entrypointErrorMessages"
                    @update:model-value="entrypointTouched = true"
                  />
                  <div class="training-job-submit__entrypoint-meta">
                    <span class="text-caption text-medium-emphasis">
                      {{ t('training_core.jobSubmit.fields.entrypointHint', '支持完整启动命令；换行或反斜杠续行将在提交时自动折叠为单条命令，附加键值对参数可在下方高级配置中补充。') }}
                    </span>
                    <span
                      v-if="!selectedProfileId"
                      class="training-job-submit__entrypoint-counter"
                      :class="{ 'text-error': normalizedEntrypointLength > 500 }"
                    >{{ normalizedEntrypointLength }} / 500</span>
                  </div>
                </v-col>
                <v-col cols="12" sm="8">
                  <div class="text-subtitle-2 mb-2">{{ t('training_core.jobSubmit.fields.maxRuntime', '最大运行时长') }}</div>
                  <div class="training-job-submit__runtime">
                    <v-text-field
                      v-model.number="form.runtimeValue"
                      class="training-job-submit__runtime-input"
                      type="number"
                      min="0.01"
                      step="0.01"
                      :max="form.runtimeUnit === 'day' ? 7 : 168"
                      density="compact"
                      variant="outlined"
                      hide-details
                      :disabled="form.runtimeUnit === 'unlimited'"
                      :aria-label="t('training_core.jobSubmit.fields.maxRuntime', '最大运行时长')"
                    />
                    <v-btn-toggle v-model="form.runtimeUnit" class="training-job-submit__runtime-toggle" mandatory color="primary" variant="outlined" density="compact" rounded="lg">
                      <v-btn value="hour" rounded="0">{{ t('training_core.jobSubmit.runtime.hours', '小时') }}</v-btn>
                      <v-btn value="day" rounded="0">{{ t('training_core.jobSubmit.runtime.days', '天') }}</v-btn>
                      <v-btn value="unlimited" rounded="0">{{ t('training_core.jobSubmit.runtime.unlimited', '不限') }}</v-btn>
                    </v-btn-toggle>
                  </div>
                  <div class="training-job-submit__runtime-presets">
                    <v-btn
                      v-for="preset in runtimePresets"
                      :key="preset.seconds"
                      type="button"
                      size="x-small"
                      rounded="lg"
                      :variant="maxRuntimeSeconds === preset.seconds ? 'tonal' : 'outlined'"
                      :color="maxRuntimeSeconds === preset.seconds ? 'primary' : 'default'"
                      class="training-job-submit__runtime-preset"
                      @click="applyRuntimePreset(preset.seconds)"
                    >
                      {{ preset.label }}
                    </v-btn>
                  </div>
                </v-col>
                <v-col cols="12" sm="4">
                  <div class="text-subtitle-2 mb-2">{{ t('training_core.jobSubmit.fields.priority', '优先级') }}</div>
                  <v-select
                    v-model="form.priority"
                    :items="priorityOptions"
                    item-title="label"
                    item-value="value"
                    :aria-label="t('training_core.jobSubmit.fields.priority', '优先级')"
                    density="compact"
                    variant="outlined"
                    hide-details="auto"
                  />
                </v-col>
              </v-row>

              <v-expansion-panels variant="accordion" class="training-job-submit__advanced-panel">
                <v-expansion-panel :title="t('training_core.jobSubmit.sections.advanced', '高级配置')">
                  <v-expansion-panel-text>
                    <section class="training-job-submit__subblock">
                      <div class="text-subtitle-2 mb-2">{{ argsPanelTitle }}</div>
                      <KeyValueEditor
                        v-if="!selectedProfileId"
                        v-model="form.args"
                        :key-label="t('training_core.jobSubmit.advanced.argName', '参数')"
                        :value-label="t('training_core.jobSubmit.advanced.argValue', '值')"
                        :key-placeholder="t('training_core.jobSubmit.advanced.argKeyPlaceholder', '--batch-size')"
                        :value-placeholder="t('training_core.jobSubmit.advanced.argValuePlaceholder', '32')"
                        :add-label="t('training_core.jobSubmit.actions.addArg', '添加参数')"
                        :remove-label="t('training_core.jobSubmit.actions.removeArg', '删除参数')"
                        :empty-text="t('training_core.jobSubmit.advanced.noArgs', '未配置启动参数')"
                      />
                      <v-alert v-else type="info" density="compact" variant="tonal">
                        {{ t('training_core.jobSubmit.datasets.profileArgsReadOnly') }}
                      </v-alert>
                    </section>

                    <v-divider class="my-4" />

                    <section class="training-job-submit__subblock">
                      <div class="text-subtitle-2 mb-2">{{ envPanelTitle }}</div>
                      <KeyValueEditor
                        v-model="form.envVars"
                        :key-label="t('training_core.jobSubmit.advanced.envName', '变量名')"
                        :value-label="t('training_core.jobSubmit.advanced.envValue', '值')"
                        :key-placeholder="t('training_core.jobSubmit.advanced.envKeyPlaceholder', 'OMP_NUM_THREADS')"
                        :value-placeholder="t('training_core.jobSubmit.advanced.envValuePlaceholder', '8')"
                        :add-label="t('training_core.jobSubmit.actions.addEnvVar', '添加变量')"
                        :remove-label="t('training_core.jobSubmit.actions.removeEnvVar', '删除变量')"
                        :empty-text="t('training_core.jobSubmit.advanced.noEnvVars', '未配置额外环境变量')"
                      />
                    </section>

                    <v-divider class="my-4" />

                    <section class="training-job-submit__subblock">
                      <div class="text-subtitle-2 mb-2">{{ credentialsPanelTitle }}</div>
                      <v-autocomplete
                        v-model="form.selectedSecretRefs"
                        :items="secretOptions"
                        item-title="label"
                        item-value="name"
                        multiple
                        chips
                        closable-chips
                        clearable
                        density="comfortable"
                        variant="outlined"
                        hide-details="auto"
                        :label="t('training_core.jobSubmit.credentials.label', '项目凭证引用')"
                        :hint="t('training_core.jobSubmit.credentials.description', '仅以引用方式注入任务，不明文读取或展示密钥。')"
                        :placeholder="secretOptions.length ? t('training_core.jobSubmit.credentials.placeholder', '搜索项目凭证') : t('training_core.jobSubmit.credentials.empty', '项目内暂无可用凭证')"
                        :disabled="secretOptions.length === 0"
                      />
                    </section>

                    <v-divider class="my-4" />

                    <v-switch
                      v-model="form.autoRetryEnabled"
                      color="primary"
                      density="compact"
                      inset
                      hide-details
                      :label="t('training_core.jobSubmit.retry.infrastructure', '基础设施失败自动重试')"
                    />
                    <v-row v-if="form.autoRetryEnabled" class="mt-2">
                      <v-col cols="12" sm="6">
                        <v-text-field
                          v-model.number="form.autoRetryMaxAttempts"
                          type="number"
                          min="1"
                          max="10"
                          required
                          :label="t('training_core.jobSubmit.retry.maxAttempts', '最大重试次数')"
                          density="comfortable"
                          variant="outlined"
                          hide-details="auto"
                        />
                      </v-col>
                      <v-col cols="12" sm="6">
                        <v-text-field
                          v-model.number="form.autoRetryBackoffSeconds"
                          type="number"
                          min="0"
                          max="86400"
                          required
                          :label="t('training_core.jobSubmit.retry.backoffSeconds', '退避秒数')"
                          density="comfortable"
                          variant="outlined"
                          hide-details="auto"
                        />
                      </v-col>
                    </v-row>
                  </v-expansion-panel-text>
                </v-expansion-panel>
              </v-expansion-panels>
            </v-card-text>
          </v-card>

          <v-card v-if="sourceDetailsOpen || !sourceReady" id="training-job-submit-runtime-source" variant="outlined" class="training-job-submit__card training-job-submit__source-card mb-4">
            <v-card-title class="training-job-submit__section-title">
              <v-icon icon="mdi-code-braces" />
              <div>
                <div>{{ t('training_core.jobSubmit.sections.runtimeSource', '运行来源') }}</div>
              </div>
              <v-btn
                v-if="sourceReady"
                icon="mdi-close"
                color="default"
                variant="text"
                density="compact"
                rounded="lg"
                size="small"
                :title="t('training_core.jobSubmit.actions.closeSourceDetails', '收起运行来源详情')"
                :aria-label="t('training_core.jobSubmit.actions.closeSourceDetails', '收起运行来源详情')"
                @click="sourceDetailsOpen = false"
              />
            </v-card-title>
            <v-card-text>
              <v-row>
                <v-col cols="12" md="6">
                  <v-select
                    v-model="form.envPresetId"
                    :items="envPresets"
                    item-title="name"
                    item-value="id"
                    :label="t('training_core.jobSubmit.fields.envPreset', '环境预设')"
                    density="comfortable"
                    variant="outlined"
                    hide-details="auto"
                    required
                    :rules="[v => !!v || t('training_core.jobSubmit.validation.envPresetRequired', '请选择环境预设')]"
                    :loading="loadingPresets"
                    @update:model-value="onPresetChange"
                  />
                </v-col>
                <v-col cols="12" md="6">
                  <v-select
                    v-model="form.envPresetVersionId"
                    :items="envVersions"
                    item-title="label"
                    item-value="id"
                    :label="t('training_core.jobSubmit.fields.version', '环境版本')"
                    density="comfortable"
                    variant="outlined"
                    hide-details="auto"
                    required
                    :disabled="!form.envPresetId"
                    :loading="loadingVersions"
                    :rules="[v => !!v || t('training_core.jobSubmit.validation.versionRequired', '请选择版本')]"
                  />
                </v-col>
                <v-col cols="12">
                  <v-autocomplete
                    v-model="form.selectedDatasetVersionIds"
                    data-test="dataset-version-selector"
                    :items="datasetVersionOptions"
                    item-title="label"
                    item-value="id"
                    multiple
                    chips
                    closable-chips
                    clearable
                    density="comfortable"
                    variant="outlined"
                    hide-details="auto"
                    :label="t('training_core.jobSubmit.datasets.title', '数据集版本')"
                    :placeholder="datasetVersionOptions.length ? t('training_core.jobSubmit.datasets.placeholder', '搜索并选择数据集版本') : t('training_core.jobSubmit.datasets.empty', '当前项目暂无数据集版本；若入口命令需要输入数据，请先在项目中上传')"
                    :disabled="datasetVersionOptions.length === 0"
                  />
                </v-col>
                <v-col cols="12" md="6">
                  <v-select
                    :model-value="selectedProfileId"
                    :items="profiles"
                    item-title="display_name"
                    item-value="id"
                    clearable
                    density="comfortable"
                    variant="outlined"
                    hide-details="auto"
                    :loading="loadingProfiles"
                    :disabled="form.selectedDatasetVersionIds.length === 0 || profiles.length === 0"
                    :label="t('training_core.jobSubmit.datasets.consumptionProfile')"
                    @update:model-value="selectProfile"
                  />
                </v-col>
                <v-col v-if="selectedProfileId" cols="12" md="6">
                  <v-text-field
                    :model-value="entrypointPreview"
                    readonly
                    density="comfortable"
                    variant="outlined"
                    hide-details="auto"
                    :label="t('training_core.jobSubmit.datasets.entrypointPreview')"
                  />
                </v-col>
                <v-col v-if="selectedProfileId" cols="12">
                  <v-alert type="info" density="compact" variant="tonal">
                    <div class="text-caption mb-1">{{ t('training_core.jobSubmit.datasets.argsPreview') }}</div>
                    <code>{{ argsPreview.join(' ') || '—' }}</code>
                  </v-alert>
                </v-col>
              </v-row>
            </v-card-text>
          </v-card>
          <v-card variant="outlined" class="training-job-submit__card">
            <v-card-text><ArtifactOutputsEditor v-model="artifactOutputs" /></v-card-text>
          </v-card>
        </div>

        <aside class="training-job-submit__summary-column">
          <JobSubmitSummary
            :project-label="projectLabel"
            :experiment-label="experimentLabel"
            :environment-label="selectedEnvironmentLabel"
            :dataset-label="datasetSelectionLabel"
            :resource-kind="resourceSelection.kind"
            :gpu-count="totalGpuCount"
            :vendor="resourceSelection.vendor"
            :gpu-model="resourceSelection.gpuModel"
            :min-memory-gb="resourceSelection.minMemoryGb"
            :free-gpus="selectedFreeGpuCount"
            :total-gpus="selectedTotalGpuCount"
            :max-free-gpus-per-node="gpuCapacity.maxFreePerNode"
            :cpu-nodes="cpuNodes"
            :node-labels="selectedNodeLabels"
            :manual-nodes="resourceSelection.manualNodes"
            :manual-nodes-ready="manualNodesReady"
            :resource-invalid="Boolean(resourceError) || capacityLoadFailed"
            :resource-error="resourceError || (capacityLoadFailed ? t('training_core.jobSubmit.validation.capacityError', '无法读取集群资源，请稍后重试') : '')"
            :cpu-model="resourceSelection.cpuModel"
            :cpu-architecture="resourceSelection.cpuArchitecture"
            :cpu-cores="resourceSelection.cpuCores"
            :memory-gib="resourceSelection.memoryGib"
            :runtime-label="formatRuntime(maxRuntimeSeconds)"
            :priority-label="selectedPriorityLabel"
            :secret-count="form.selectedSecretRefs.length"
            :ready="canSubmit"
            :blockers="submitBlockers"
            :loading-capacity="loadingCapacity"
            :submitting="submitting"
          />
        </aside>
      </div>

      <div class="training-job-submit__actions">
        <div class="training-job-submit__actions-status">
          <div class="text-caption text-medium-emphasis">{{ submitSummary }}</div>
          <div
            v-if="!canSubmit && submitBlockers.length"
            class="training-job-submit__actions-blockers text-caption text-warning"
            role="status"
            aria-live="polite"
          >
            {{ t('training_core.jobSubmit.validation.blockedTitle', '还不能提交，请先完成：') }}
            {{ submitBlockers.join('；') }}
          </div>
        </div>
        <div class="training-job-submit__actions-buttons d-flex align-center ga-2">
          <v-btn
            type="button"
            color="default"
            variant="outlined"
            rounded="lg"
            class="training-job-submit__actions-cancel"
            @click="goBack()"
          >{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-tooltip
            :disabled="canSubmit || submitting"
            location="top"
            max-width="360"
          >
            <template #activator="{ props: tooltipProps }">
              <span v-bind="tooltipProps" class="training-job-submit__actions-submit-wrap">
                <v-btn
                  type="submit"
                  color="primary"
                  variant="flat"
                  rounded="lg"
                  prepend-icon="mdi-send"
                  class="training-job-submit__actions-submit"
                  :loading="submitting"
                  :disabled="!canSubmit"
                >
                  {{ t('training_core.jobSubmit.actions.submit', '提交任务') }}
                </v-btn>
              </span>
            </template>
            <div class="training-job-submit__blocker-list">
              <div class="text-caption mb-1">{{ t('training_core.jobSubmit.validation.blockedTitle', '还不能提交，请先完成：') }}</div>
              <ul>
                <li v-for="reason in submitBlockers" :key="reason">{{ reason }}</li>
              </ul>
            </div>
          </v-tooltip>
        </div>
      </div>
    </v-form>

  </v-container>
</template>

<script setup lang="ts">
import { ref, shallowRef, computed, nextTick, onBeforeUnmount, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import JobEntrypointEditor from './components/JobEntrypointEditor.vue'
import { datasetPlaceholder, datasetPlaceholderIssue, type DatasetPlaceholder } from './utils/datasetPlaceholder.ts'
import JobResourceSelector from './components/JobResourceSelector.vue'
import type { ClusterCapacitySnapshot, JobResourceSelection } from './types/jobResources.ts'
import TrainingCodeSource from './components/code/TrainingCodeSource.vue'
import JobSubmitSummary from './components/JobSubmitSummary.vue'
import { matchesCompute, matchingGpuCapacity, matchingNodeGpuCapacity } from './composables/matchingGpuCapacity.ts'
import ArtifactOutputsEditor from './components/ArtifactOutputsEditor.vue'
import type { ArtifactOutputRule } from './types/artifactDelivery.ts'
import KeyValueEditor, { type KeyValuePair } from './components/KeyValueEditor.vue'
import { trainingApiErrorCode, trainingApiErrorMessage, trainingApiErrorStatus, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { loadProjectDatasetReferences } from './composables/loadProjectDatasetReferences.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import { resolveDatasetVersionPrefill } from './utils/datasetVersionDeepLink.ts'
import { sameUuid } from './utils/uuid.ts'
import { formatJobPriority, jobPriorityOptions } from './utils/jobPriority.ts'

const route = useRoute()
const router = useRouter()
const { apiCall, showSuccess, showWarning, showInfo } = useTrainingApi()
const { t } = useTrainingI18n()

type RuntimeUnit = 'hour' | 'day' | 'unlimited'

interface TrainingExperimentDetail {
  id: string
  project_id: string
  name?: string | null
  git_commit_sha?: string | null
}

interface TrainingProjectSummary {
  id: string
  name: string
}

interface EnvPresetItem {
  id: string
  name: string
}

interface EnvPresetVersionItem {
  id: string
  version?: number | string | null
  label: string
  kind?: string
  spec_json?: { kind?: string; venv_archive_url?: string; venv_archive_object_key?: string }
  wheelhouse?: { status: string } | null
}

interface DatasetItem {
  id: string
  name: string
}

interface SecretItem {
  name: string
  description?: string | null
}

interface SecretOption {
  name: string
  label: string
}

interface DatasetVersionOption {
  id: string
  datasetId: string
  label: string
  placeholder: DatasetPlaceholder | null
}

interface DatasetConsumptionProfile {
  id: string
  dataset_version_id: string
  provider_plugin_id: string
  template_id: string
  display_name: string
  data_entry_path: string
  entrypoint: string
  args: string[]
  environment_requirement: string
  validation_summary: Record<string, unknown>
}

interface DatasetConsumptionProfileResponse {
  list?: DatasetConsumptionProfile[]
}

interface ListResponse<TItem> {
  list?: TItem[]
}

interface JobSubmitFormState {
  envPresetId: string | null
  envPresetVersionId: string | null
  /** 可选的用户可见任务名；留空时由后端自动生成。 */
  name: string
  entrypoint: string
  selectedDatasetVersionIds: string[]
  runtimeValue: number
  runtimeUnit: RuntimeUnit
  priority: number
  args: KeyValuePair[]
  envVars: KeyValuePair[]
  selectedSecretRefs: string[]
  autoRetryEnabled: boolean
  autoRetryMaxAttempts: number
  autoRetryBackoffSeconds: number
}

interface RetryPolicyPayload {
  enabled: boolean
  max_attempts: number
  backoff_seconds: number
  failure_types: string[]
}

type JobComputeConstraint =
  | { cpu_cores: number; memory_gib: number; cpu_model?: string; cpu_architecture?: string }
  | { cpu_cores?: never; memory_gib?: never; cpu_model: string; cpu_architecture?: string }
  | { cpu_cores?: never; memory_gib?: never; cpu_model?: string; cpu_architecture: string }

interface SubmitJobPayload {
  idempotency_key: string
  code_git_ref?: { repository_id: string; commit_sha: string }
  name?: string
  entrypoint?: string
  dataset_consumption_profile_id?: string
  env_preset_version_id: string
  dataset_version_ids: string[]
  gpu_request: {
    count: number
    kind: 'gpu' | 'cpu'
    vendor: string
    model?: string
    min_memory_gb: number
  }
  node_constraint?: {
    node_uuids?: string[]
    gpu_counts?: Record<string, number>
    compute?: JobComputeConstraint
    storage_gib?: number
  }
  max_runtime_seconds: number
  priority: number
  args?: string[]
  env_vars: Record<string, string>
  secret_refs: string[]
  retry_policy: RetryPolicyPayload
  outputs?: ArtifactOutputRule[]
  repro_bundle: {
    git_commit_sha: string
    image_digest: string
    seed: number
  }
}

interface SubmitJobResponse {
  state?: string
  job_id?: string
}

const submitting = ref(false)
const gitCodeSelection = ref<{ repository_id: string; commit_sha: string } | null>(null)
const codeSelectionBusy = ref(true)
const artifactOutputs = ref<ArtifactOutputRule[]>([])
const submitError = ref('')
let submitIntent: { fingerprint: string; key: string } | null = null
const experiment = ref<TrainingExperimentDetail | null>(null)
const project = ref<TrainingProjectSummary | null>(null)
const sourceDetailsOpen = ref(true)
const sourceDetailsTouched = ref(false)
const loadingPresets = ref(false)
const loadingVersions = ref(false)
const loadingCapacity = ref(true)
const capacityLoadFailed = ref(false)
const loadingProfiles = shallowRef(false)
const envPresets = ref<EnvPresetItem[]>([])
const envVersions = ref<EnvPresetVersionItem[]>([])
const datasets = ref<DatasetItem[]>([])
const datasetVersionOptions = ref<DatasetVersionOption[]>([])
const datasetPrefillError = ref('')
const referenceLoadError = ref('')
/** 参考数据加载失败是否因权限不足；403 时不该渲染「重试」按钮。 */
const referencePermissionDenied = ref(false)
const retryingReferences = ref(false)
const profiles = ref<DatasetConsumptionProfile[]>([])
const selectedProfileId = shallowRef('')
const secretOptions = ref<SecretOption[]>([])
const clusterCapacity = ref<ClusterCapacitySnapshot>({
  total_gpus_by_vendor: {},
  free_gpus_by_vendor: {},
  total_gpus: 0,
  free_gpus_total: 0,
  cpu_nodes: 0,
  by_node: [],
})
const storageGib = ref('')
const resourceSelection = ref<JobResourceSelection>({
  kind: 'gpu',
  gpuCount: 1,
  vendor: '',
  minMemoryGb: 0,
})

const runtimePresets = computed(() => [
  { label: t('training_core.jobSubmit.runtime.oneHour', '1 小时'), seconds: 3600 },
  { label: t('training_core.jobSubmit.runtime.sixHours', '6 小时'), seconds: 21600 },
  { label: t('training_core.jobSubmit.runtime.oneDay', '24 小时'), seconds: 86400 },
  { label: t('training_core.jobSubmit.runtime.threeDays', '3 天'), seconds: 259200 },
])

const priorityOptions = computed(() => jobPriorityOptions(t))

const form = ref<JobSubmitFormState>({
  envPresetId: null,
  envPresetVersionId: null,
  name: '',
  entrypoint: 'python train.py',
  selectedDatasetVersionIds: [],
  runtimeValue: 1,
  runtimeUnit: 'hour',
  priority: 0,
  args: [],
  envVars: [],
  selectedSecretRefs: [],
  autoRetryEnabled: false,
  autoRetryMaxAttempts: 2,
  autoRetryBackoffSeconds: 300,
})

const projectId = computed(() => experiment.value?.project_id || '')
watch(projectId, () => { gitCodeSelection.value = null; codeSelectionBusy.value = true })
const submitExperimentId = computed(() => trainingRouteParam(route, 'experimentId'))
const { goBack } = useTrainingPageBack({
  fallback: () => {
    if (submitExperimentId.value) return `/plugins/training-core/experiments/${submitExperimentId.value}`
    if (projectId.value) return `/plugins/training-core/projects/${projectId.value}`
    return '/plugins/training-core/projects'
  },
})
const sourceReady = computed(() => Boolean(form.value.envPresetVersionId))
const projectLabel = computed(() => project.value?.name || t('training_core.jobSubmit.selection.pending', '待选择'))
const experimentLabel = computed(() => experiment.value?.name || t('training_core.jobSubmit.selection.pending', '待选择'))
const selectedProfile = computed(() => (
  profiles.value.find(profile => profile.id === selectedProfileId.value) ?? null
))
const entrypointPreview = computed(() => selectedProfile.value?.entrypoint ?? '')
const argsPreview = computed(() => selectedProfile.value?.args ?? [])
const runtimeValid = computed(() => {
  if (form.value.runtimeUnit === 'unlimited') return true
  const value = Number(form.value.runtimeValue)
  return Number.isFinite(value) && value >= 0.01 && value <= (form.value.runtimeUnit === 'day' ? 7 : 168)
})
const runtimeError = computed(() => runtimeValid.value ? '' : t(
  'training_core.jobSubmit.validation.runtimeInvalid', '请输入有效的运行时长（0.01 至允许的最大值）',
))
const maxRuntimeSeconds = computed(() => {
  if (form.value.runtimeUnit === 'unlimited') return 0
  if (!runtimeValid.value) return Number.NaN
  return Math.round(Number(form.value.runtimeValue) * (form.value.runtimeUnit === 'day' ? 86400 : 3600))
})
const isCpuMode = computed(() => resourceSelection.value.kind === 'cpu')
const computeRequested = computed(() => {
  const { cpuCores, memoryGib, cpuModel, cpuArchitecture } = resourceSelection.value
  return cpuCores !== undefined || memoryGib !== undefined || Boolean(cpuModel || cpuArchitecture)
})
const computeError = computed(() => {
  if (storageGib.value && (!Number.isInteger(Number(storageGib.value)) || Number(storageGib.value) < 1 || Number(storageGib.value) > 1048576)) return t('training_core.storageInvalid', '存储空间请输入 1 到 1048576 之间的整数')
  if (!computeRequested.value) return ''
  const { cpuCores, memoryGib } = resourceSelection.value
  const version = envVersions.value.find(item => item.id === form.value.envPresetVersionId)
  const kind = version?.kind || version?.spec_json?.kind
  if (kind && kind !== 'docker' && kind !== 'venv') {
    return t('training_core.jobSubmit.resources.unsupportedCompute', '当前运行环境不支持 CPU 和内存限额。')
  }
  // CPU 型号可独立选择；两个数值均不填写时由既有调度策略采用环境预设。
  if (cpuCores === undefined && memoryGib === undefined) return ''
  const maxCores = kind === 'venv' ? 32 : 65536
  const maxMemory = kind === 'venv' ? 1024 : 1048576
  if (cpuCores === undefined || !Number.isInteger(cpuCores) || cpuCores < 1 || cpuCores > maxCores
    || memoryGib === undefined || !Number.isInteger(memoryGib) || memoryGib < 1 || memoryGib > maxMemory) {
    return t('training_core.jobSubmit.resources.invalidCompute', '请输入 1 至 {cores} vCPU 和 1 至 {memory} GiB 内存。', {
      cores: maxCores, memory: maxMemory,
    })
  }
  return ''
})
const selectedNodes = computed(() => resourceSelection.value.manualNodes ? (resourceSelection.value.nodes || []) : [])
const resourceError = computed(() => {
  if (selectedNodes.value.length > 8) {
    return t('training_core.jobSubmit.resources.distributedNodeLimit', '分布式任务最多可选 8 个节点。')
  }
  const version = envVersions.value.find(item => item.id === form.value.envPresetVersionId)
  if (selectedNodes.value.length > 1 && version && (version.kind || version.spec_json?.kind) !== 'docker') {
    return t('training_core.jobSubmit.resources.distributedDockerRequired', '多节点任务需要 Docker 运行环境。')
  }
  return computeError.value
})
const nodesById = computed(() => new Map(clusterCapacity.value.by_node.map(node => [node.node_uuid, node])))
const selectedNodeLabels = computed(() => selectedNodes.value.map(({ nodeId }) => nodesById.value.get(nodeId)?.node_name || nodeId))
const totalGpuCount = computed(() => resourceSelection.value.manualNodes
  ? selectedNodes.value.reduce((total, node) => total + node.gpuCount, 0)
  : resourceSelection.value.gpuCount)
const cpuNodes = computed(() => resourceSelection.value.manualNodes
  ? selectedNodes.value.filter(({ nodeId }) => {
    const node = nodesById.value.get(nodeId)
    return node && matchesCompute(node, resourceSelection.value)
  }).length
  : computeRequested.value
    ? clusterCapacity.value.by_node.filter(node => matchesCompute(node, resourceSelection.value)).length
    : Math.max(0, Number(clusterCapacity.value.cpu_nodes || 0)))
const manualNodesReady = computed(() => {
  const nodes = selectedNodes.value
  if (nodes.length === 0 || nodes.length > 500) return false
  if (isCpuMode.value) return nodes.length === 1 && cpuNodes.value === 1
  return totalGpuCount.value <= 500 && nodes.every(({ nodeId, gpuCount }) => {
    const node = nodesById.value.get(nodeId)
    return node && gpuCount >= 1 && matchingNodeGpuCapacity(node, resourceSelection.value).total >= gpuCount
  })
})
const gpuCapacity = computed(() => matchingGpuCapacity(clusterCapacity.value, resourceSelection.value))
const summaryGpuCapacity = computed(() => resourceSelection.value.manualNodes
  ? matchingGpuCapacity({
    ...clusterCapacity.value,
    free_gpus_by_vendor: {},
    total_gpus_by_vendor: {},
    by_node: selectedNodes.value.flatMap(({ nodeId }) => {
      const node = nodesById.value.get(nodeId)
      return node ? [node] : []
    }),
  }, resourceSelection.value)
  : gpuCapacity.value)
const selectedFreeGpuCount = computed(() => isCpuMode.value ? 0 : summaryGpuCapacity.value.free)
const selectedTotalGpuCount = computed(() => isCpuMode.value ? 0 : summaryGpuCapacity.value.total)
const selectedPriorityLabel = computed(() =>
  formatJobPriority(form.value.priority, t, t('training_core.jobSubmit.selection.pending', '待选择'))
)
const argsPanelTitle = computed(() => t(
  'training_core.jobSubmit.advanced.argsSummary',
  '启动参数 · {count} 项',
  { count: selectedProfile.value?.args.length ?? form.value.args.filter(pair => pair[0].trim()).length },
))
const envPanelTitle = computed(() => t(
  'training_core.jobSubmit.advanced.envSummary',
  '环境变量 · {count} 项',
  { count: form.value.envVars.filter(pair => pair[0].trim()).length },
))
const credentialsPanelTitle = computed(() => t(
  'training_core.jobSubmit.credentials.summary',
  '凭证引用 · {count} 项',
  { count: form.value.selectedSecretRefs.length },
))
/**
 * 提交前置条件的缺口清单；空数组表示可以提交。
 *
 * 逐项列出而不是只给一个布尔，是为了让禁用按钮能用 tooltip 直接说明原因 ——
 * 否则用户只看到灰按钮，阻塞原因散落在页面其它区域。
 */
const dependencyBlocker = computed(() => {
  const version = envVersions.value.find(item => item.id === form.value.envPresetVersionId)
  if (!version || (version.spec_json?.kind || version.kind) !== 'venv') return ''
  if (version.spec_json?.venv_archive_url || version.spec_json?.venv_archive_object_key) return ''
  const status = version.wheelhouse?.status
  if (status === 'ready') return ''
  return status === 'building' || status === 'pending'
    ? t('training_core.jobSubmit.dependenciesBuilding', '正在构建环境依赖，请在构建完成后刷新状态。')
    : t('training_core.jobSubmit.dependenciesMissing', '环境依赖不可用，请在环境预设中检查构建记录。')
})

async function refreshDependencies() {
  const { envPresetId, envPresetVersionId } = form.value
  await onPresetChange(envPresetId)
  if (form.value.envPresetId === envPresetId && envVersions.value.some(item => item.id === envPresetVersionId)) {
    form.value.envPresetVersionId = envPresetVersionId
  }
}

const selectedDatasetPlaceholders = computed(() => {
  const ids = new Set(form.value.selectedDatasetVersionIds)
  return datasetVersionOptions.value.flatMap(option => ids.has(option.id) && option.placeholder ? [option.placeholder] : [])
})
const datasetReferenceError = computed(() => {
  if (selectedProfileId.value) return ''
  const issue = datasetPlaceholderIssue(form.value.entrypoint || '', selectedDatasetPlaceholders.value)
  return issue === 'malformed'
    ? t('training_core.jobSubmit.datasets.placeholderMalformed', '数据集目录变量格式不完整或无效，请使用选定数据集的快捷填充。')
    : issue === 'unselected'
      ? t('training_core.jobSubmit.datasets.placeholderUnselected', '入口命令引用了未选中的数据集版本，请重新选择或删除该变量。')
      : ''
})

const submitBlockers = computed<string[]>(() => {
  const blockers: string[] = []
  if (runtimeError.value) blockers.push(runtimeError.value)
  if (dependencyBlocker.value) blockers.push(dependencyBlocker.value)
  if (codeSelectionBusy.value) blockers.push(t('training_core.codeSource.loadingSelection', '请选择有效的代码版本'))
  if (!form.value.envPresetVersionId) {
    blockers.push(t('training_core.jobSubmit.validation.envPresetRequired', '请选择运行环境'))
  }
  // 消费模板描述「如何读取数据集」，没有数据集时它无从生效，后端会拒绝。
  if (selectedProfileId.value && form.value.selectedDatasetVersionIds.length === 0) {
    blockers.push(t('training_core.jobSubmit.validation.datasetRequired', '已选数据消费模板，请同时选择数据集版本'))
  }
  if (!selectedProfileId.value && !form.value.entrypoint.trim()) {
    blockers.push(t('training_core.jobSubmit.validation.entrypointRequired', '请填写入口命令'))
  }
  if (datasetReferenceError.value) blockers.push(datasetReferenceError.value)
  if (!selectedProfileId.value && normalizedEntrypointLength.value > 500) blockers.push(t('training_core.jobSubmit.validation.entrypointTooLong', '规范化后的入口命令不能超过 500 个字符'))
  if (loadingCapacity.value) {
    blockers.push(t('training_core.jobSubmit.validation.capacityLoading', '正在读取集群资源，请稍候'))
  }
  if (capacityLoadFailed.value) blockers.push(t('training_core.jobSubmit.validation.capacityError', '无法读取集群资源，请稍后重试'))
  if (resourceError.value) blockers.push(resourceError.value)
  const resourceReady = resourceSelection.value.manualNodes ? manualNodesReady.value : isCpuMode.value
    ? cpuNodes.value >= 1
    : Boolean(resourceSelection.value.vendor)
      && gpuCapacity.value.maxTotalPerNode >= resourceSelection.value.gpuCount
  if (!resourceReady) {
    blockers.push(
      isCpuMode.value
        ? t('training_core.jobSubmit.resources.cpuNodesUnavailable', '暂无可调度 CPU 任务的在线节点')
        : t('training_core.jobSubmit.resources.unavailableSummary', '当前没有满足资源要求的在线节点'),
    )
  }
  return blockers
})
const canSubmit = computed(() => submitBlockers.value.length === 0)
const submitSummary = computed(() => {
  if (isCpuMode.value) {
    return cpuNodes.value > 0
      ? t('training_core.jobSubmit.summaryCpu', 'CPU · 单节点 · 最长 {runtime}', {
        runtime: formatRuntime(maxRuntimeSeconds.value),
      })
      : t('training_core.jobSubmit.resources.cpuUnavailableSummary', '暂无可调度 CPU 任务的在线节点')
  }
  const eligible = resourceSelection.value.manualNodes ? manualNodesReady.value : gpuCapacity.value.maxTotalPerNode >= resourceSelection.value.gpuCount
  return eligible
    ? t('training_core.jobSubmit.summary', '{gpus} 张 GPU · 最长 {runtime}', { gpus: totalGpuCount.value, runtime: formatRuntime(maxRuntimeSeconds.value) })
    : t('training_core.jobSubmit.resources.unavailableSummary', '暂无可用 GPU')
})
const selectedEnvironmentLabel = computed(() => {
  const preset = envPresets.value.find(item => item.id === form.value.envPresetId)
  const version = envVersions.value.find(item => item.id === form.value.envPresetVersionId)
  return preset && version
    ? `${preset.name} · ${version.label}`
    : t('training_core.jobSubmit.selection.pending', '待选择')
})
const datasetSelectionLabel = computed(() => form.value.selectedDatasetVersionIds.length
  ? t('training_core.jobSubmit.selection.versionCount', '{count} 个版本', { count: form.value.selectedDatasetVersionIds.length })
  : t('training_core.jobSubmit.selection.optional', '可选'))

interface SubmitBreadcrumbItem {
  label: string
  to?: string
}

const breadcrumbItems = computed<SubmitBreadcrumbItem[]>(() => [
  { label: t('training_core.jobSubmit.breadcrumbTrainingProjects', '训练项目'), to: '/plugins/training-core/projects' },
  { label: projectLabel.value, to: projectId.value ? `/plugins/training-core/projects/${projectId.value}` : undefined },
  { label: experimentLabel.value, to: submitExperimentId.value ? `/plugins/training-core/experiments/${submitExperimentId.value}` : undefined },
  { label: t('training_core.jobSubmit.breadcrumbSubmit', '提交训练任务') },
])

/** 加载实验详情，后续项目作用域数据均依赖 experiment.project_id。 */
async function loadExperiment(): Promise<void> {
  const expId = trainingRouteParam(route, 'experimentId')
  if (!expId) {
    submitError.value = t('training_core.jobSubmit.errors.missingExperimentId', '实验 ID 缺失')
    return
  }
  try {
    const resp = await apiCall<TrainingExperimentDetail>(
      c => c.get<TrainingExperimentDetail>(trainingEndpoints.experiments.detail(expId)),
      { silent: true },
    )
    experiment.value = resp
    await loadProject()
  } catch (err: unknown) {
    submitError.value = t('training_core.jobSubmit.errors.experimentLoadFailed', '无法加载实验信息: {message}', {
      message: trainingApiErrorMessage(err, t('training_core.common.errors.unknown', '未知错误')),
    })
  }
}

/** 读取项目名称用于真实面包屑和提交摘要，不把项目 UUID 暴露给用户。 */
async function loadProject(): Promise<void> {
  const pid = experiment.value?.project_id
  if (!pid) return
  try {
    const resp = await apiCall<TrainingProjectSummary>(
      client => client.get<TrainingProjectSummary>(trainingEndpoints.projects.detail(pid)),
      { silent: true },
    )
    project.value = resp
  } catch {
    project.value = null
  }
}

/** 标记参考数据加载失败；403 要给出权限提示而不是「请重试」。 */
function markReferenceLoadFailed(error?: unknown): void {
  // 集群容量、项目密钥等选项需要管理员权限。403 下重试永远不会成功，
  // 统一提示「暂时无法加载，请重试」会让普通用户反复点一个注定失败的按钮。
  if (trainingApiErrorStatus(error) === 403) {
    referencePermissionDenied.value = true
    referenceLoadError.value = t(
      'training_core.jobSubmit.errors.referencePermissionDenied',
      '部分提交选项需要更高权限，请联系管理员。',
    )
    return
  }
  referencePermissionDenied.value = false
  referenceLoadError.value = t(
    'training_core.jobSubmit.errors.referenceLoadFailed',
    '部分提交选项暂时无法加载，请重试。',
  )
}

async function loadPresets(): Promise<void> {
  const pid = projectId.value
  if (!pid) return
  loadingPresets.value = true
  try {
    const resp = await apiCall<ListResponse<EnvPresetItem>>(
      c => c.get<ListResponse<EnvPresetItem>>(trainingEndpoints.projects.envPresets(pid)),
      { silent: true },
    )
    if (resp === null) throw new Error('presets')
    envPresets.value = resp?.list ?? []
  } catch (error) {
    envPresets.value = []
    markReferenceLoadFailed(error)
  } finally {
    loadingPresets.value = false
  }
}

let versionRequest: AbortController | undefined

/** 切换环境预设时加载项目作用域版本，并在只有一个版本时自动选中。 */
async function onPresetChange(presetId: string | null): Promise<void> {
  versionRequest?.abort()
  loadingVersions.value = false
  form.value.envPresetVersionId = null
  envVersions.value = []
  if (!presetId) return
  versionRequest = new AbortController()
  const { signal } = versionRequest
  const pid = projectId.value
  const current = () => !signal.aborted && pid === projectId.value && presetId === form.value.envPresetId
  loadingVersions.value = true
  try {
    const resp = await apiCall<ListResponse<Omit<EnvPresetVersionItem, 'label'>>>(
      c => c.get<ListResponse<Omit<EnvPresetVersionItem, 'label'>>>(trainingEndpoints.projects.envPresetVersions(pid, presetId), { signal }),
      { silent: true },
    )
    if (!current()) return
    if (resp === null) throw new Error('preset-versions')
    const items = resp?.list ?? []
    envVersions.value = items.map((item, index) => ({
      ...item,
      label: String(item.version ?? '').trim()
        ? t('training_core.jobSubmit.versionLabel', 'v{version}', { version: String(item.version) })
        : t('training_core.jobSubmit.unnamedVersion', '未命名版本 {number}', { number: index + 1 }),
    }))
    if (envVersions.value.length === 1) {
      form.value.envPresetVersionId = envVersions.value[0].id
    }
  } catch (error) {
    if (!current()) return
    envVersions.value = []
    markReferenceLoadFailed(error)
  } finally {
    if (current()) loadingVersions.value = false
  }
}

/** 加载项目数据集及其版本，提交时只传 dataset_version_ids。 */
let datasetReferenceSerial = 0
let disposed = false
onBeforeUnmount(() => {
  disposed = true
  versionRequest?.abort()
  ++datasetReferenceSerial
  ++profileRequestVersion
})
async function loadDatasets(): Promise<void> {
  const serial = ++datasetReferenceSerial
  const pid = projectId.value
  if (!pid) return
  datasetPrefillError.value = ''
  try {
    const groups = await loadProjectDatasetReferences(apiCall, pid, () => serial === datasetReferenceSerial && pid === projectId.value)
    if (serial !== datasetReferenceSerial || pid !== projectId.value) return
    if (groups.some(group => !sameUuid(group.dataset.project_id, pid))) throw new Error('Dataset project scope unavailable')
    datasets.value = groups.map(group => group.dataset)
    const versionGroups = groups.map(({dataset, versions}) => versions.map((version, index) => ({
      id: version.id,
      datasetId: dataset.id,
      placeholder: datasetPlaceholder(version.id, dataset.id, dataset.name?.trim() || t('training_core.jobSubmit.datasets.unnamedDataset', '未命名数据集'), version.version),
      label: `${dataset.name?.trim() || t('training_core.jobSubmit.datasets.unnamedDataset', '未命名数据集')} / ${version.version.trim() || t('training_core.jobSubmit.datasets.unnamedVersion', '未命名版本 {number}', { number: index + 1 })}`,
    })))
    datasetVersionOptions.value = versionGroups.flat()
    const prefill = resolveDatasetVersionPrefill(route.query.datasetVersionId, datasetVersionOptions.value)
    if (prefill.status === 'matched') {
      form.value.selectedDatasetVersionIds = [prefill.id]
    } else if (prefill.status === 'invalid') {
      datasetPrefillError.value = t(
        'training_core.jobSubmit.datasets.prefillUnavailable',
        '链接中的数据集版本无法在当前项目中验证，请从列表重新选择。',
      )
    }
  } catch (error) {
    if (serial !== datasetReferenceSerial || pid !== projectId.value) return
    datasets.value = []
    datasetVersionOptions.value = []
    form.value.selectedDatasetVersionIds = []
    markReferenceLoadFailed(error)
    if (route.query.datasetVersionId !== undefined) {
      datasetPrefillError.value = t(
        'training_core.jobSubmit.datasets.prefillValidationFailed',
        '暂时无法验证链接中的数据集版本，请稍后重试或从列表选择。',
      )
    }
  }
}

let profileRequestVersion = 0

/** 仅加载当前已选数据集版本可见的消费模板。 */
async function loadProfilesForSelectedVersions(): Promise<void> {
  const requestVersion = ++profileRequestVersion
  const selectedIds = new Set(form.value.selectedDatasetVersionIds)
  const selectedVersions = datasetVersionOptions.value.filter(item => selectedIds.has(item.id))
  profiles.value = []
  selectedProfileId.value = ''
  if (selectedVersions.length === 0) {
    loadingProfiles.value = false
    return
  }
  loadingProfiles.value = true
  try {
    const groups = await Promise.all(selectedVersions.map(async (version) => {
      try {
        const response = await apiCall<DatasetConsumptionProfileResponse>(
          client => client.get<DatasetConsumptionProfileResponse>(
            trainingEndpoints.datasets.consumptionProfiles(version.datasetId, version.id),
          ),
          { silent: true },
        )
        return response?.list ?? []
      } catch {
        return []
      }
    }))
    if (requestVersion !== profileRequestVersion) return
    profiles.value = groups.flat()
    if (!profiles.value.some(profile => profile.id === selectedProfileId.value)) {
      selectedProfileId.value = ''
    }
  } finally {
    if (requestVersion === profileRequestVersion) loadingProfiles.value = false
  }
}

function selectProfile(profileId: string | null): void {
  selectedProfileId.value = profileId ?? ''
}

/** 从顶部选择摘要回到真实表单区域，避免摘要按钮成为无效装饰。 */
function focusSection(id: string): void {
  sourceDetailsTouched.value = true
  sourceDetailsOpen.value = true
  void nextTick(() => {
    document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

/** 加载项目 Secret 引用选项，前端只使用名称引用，不读取明文。 */
async function loadSecrets(): Promise<void> {
  const pid = projectId.value
  if (!pid) return
  try {
    const resp = await apiCall<ListResponse<SecretItem>>(
      c => c.get<ListResponse<SecretItem>>(trainingEndpoints.projects.secrets(pid)),
      { silent: true },
    )
    if (resp === null) throw new Error('secrets')
    const items = resp?.list ?? []
    secretOptions.value = items.map((item) => ({
      name: item.name,
      label: `${item.name}${item.description ? ' / ' + item.description : ''}`,
    }))
  } catch (error) {
    secretOptions.value = []
    markReferenceLoadFailed(error)
  }
}

async function retryReferences(): Promise<void> {
  if (retryingReferences.value) return
  retryingReferences.value = true
  referenceLoadError.value = ''
  referencePermissionDenied.value = false
  try {
    await Promise.all([loadPresets(), loadDatasets(), loadSecrets(), loadClusterCapacity()])
    if (!disposed && form.value.envPresetId && !form.value.envPresetVersionId && !loadingVersions.value) {
      await onPresetChange(form.value.envPresetId)
    }
  } finally {
    retryingReferences.value = false
  }
}

/** 加载调度器提供的脱敏 GPU 库存，供厂商与卡数约束使用。 */
async function loadClusterCapacity(): Promise<void> {
  loadingCapacity.value = true
  capacityLoadFailed.value = false
  try {
    const response = await apiCall<ClusterCapacitySnapshot>(
      client => client.get<ClusterCapacitySnapshot>(trainingEndpoints.clusterCapacity.get(projectId.value)),
      { silent: true },
    )
    if (response === null) throw new Error('capacity')
    clusterCapacity.value = response
      ? {
        ...response,
        cpu_nodes: Math.max(0, Number(response.cpu_nodes || 0)),
        by_node: Array.isArray(response.by_node) ? response.by_node : [],
      }
      : clusterCapacity.value
    if (resourceSelection.value.kind === 'cpu') return
    const selectableVendors = Object.entries(clusterCapacity.value.total_gpus_by_vendor || {})
      .filter(([, count]) => Number(count) > 0)
      .map(([vendor]) => vendor)
      .sort()
    const vendor = selectableVendors.includes(resourceSelection.value.vendor)
      ? resourceSelection.value.vendor
      : (selectableVendors[0] || '')
    const gpuModel = vendor === resourceSelection.value.vendor ? resourceSelection.value.gpuModel : ''
    const { maxTotalPerNode } = matchingGpuCapacity(clusterCapacity.value, {
      ...resourceSelection.value,
      vendor,
      gpuModel,
    })
    resourceSelection.value = {
      ...resourceSelection.value,
      vendor,
      gpuModel,
      gpuCount: Math.max(1, Math.min(resourceSelection.value.gpuCount, maxTotalPerNode)),
    }
  } catch (error) {
    capacityLoadFailed.value = true
    clusterCapacity.value = {
      total_gpus_by_vendor: {},
      free_gpus_by_vendor: {},
      total_gpus: 0,
      free_gpus_total: 0,
      cpu_nodes: 0,
      by_node: [],
    }
    markReferenceLoadFailed(error)
  } finally {
    loadingCapacity.value = false
  }
}

watch(
  () => [...form.value.selectedDatasetVersionIds],
  () => { void loadProfilesForSelectedVersions() },
)

watch(sourceReady, (ready) => {
  if (ready && !sourceDetailsTouched.value) sourceDetailsOpen.value = false
})

/** 应用常用运行时长快捷值，并同步数值与单位。 */
function applyRuntimePreset(seconds: number): void {
  if (seconds % 86400 === 0) {
    form.value.runtimeValue = seconds / 86400
    form.value.runtimeUnit = 'day'
    return
  }
  form.value.runtimeValue = seconds / 3600
  form.value.runtimeUnit = 'hour'
}

/** 格式化任务时限摘要。 */
function formatRuntime(seconds: number): string {
  if (!Number.isFinite(seconds)) return '—'
  if (seconds === 0) return t('training_core.jobSubmit.runtime.unlimited', '不限')
  if (seconds % 86400 === 0) return t('training_core.jobSubmit.runtime.dayCount', '{count} 天', { count: seconds / 86400 })
  return t('training_core.jobSubmit.runtime.hourCount', '{count} 小时', { count: Number((seconds / 3600).toFixed(6)) })
}

/** 将参数键值对转成后端接受的命令参数字符串数组。 */
function buildArgs(pairs: KeyValuePair[]): string[] {
  const args: string[] = []
  for (const [key, value] of pairs) {
    const safeKey = key.trim()
    if (!safeKey) continue
    args.push(safeKey)
    if (value !== '') args.push(value)
  }
  return args
}

const entrypointTouched = ref(false)
const normalizedEntrypointLength = computed(() => normalizeEntrypoint(form.value.entrypoint || '').length)
const entrypointErrorMessages = computed(() => {
  if (selectedProfileId.value) return []
  const normalized = normalizeEntrypoint(form.value.entrypoint || '')
  if (entrypointTouched.value && !normalized) {
    return [t('training_core.jobSubmit.validation.entrypointRequired', '请输入入口命令')]
  }
  if (normalized.length > 500) {
    return [t('training_core.jobSubmit.validation.entrypointTooLong', '规范化后的入口命令不能超过 500 个字符')]
  }
  return datasetReferenceError.value ? [datasetReferenceError.value] : []
})

const entrypointPresets = [
  { label: 'python', command: 'python train.py' },
  { label: 'torchrun', command: 'torchrun --nproc_per_node=1 train.py' },
  { label: 'accelerate', command: 'accelerate launch train.py' },
] as const

/** 将多行/反斜杠续行的入口命令规范化为单行，避免携带控制字符被后端拒绝。 */
function normalizeEntrypoint(raw: string): string {
  return raw
    .replace(/\\\r?\n\s*/g, ' ')
    .replace(/[\r\n]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
}

/** 将环境变量键值对转成 JSON 对象，空 key 会被丢弃。 */
function buildEnvVars(pairs: KeyValuePair[]): Record<string, string> {
  const envVars: Record<string, string> = {}
  for (const [key, value] of pairs) {
    const safeKey = key.trim()
    if (safeKey) envVars[safeKey] = value
  }
  return envVars
}

/** 提交训练任务，所有多模型写入和资源预留由后端 service 事务处理。 */
async function submit(): Promise<void> {
  if (submitting.value || dependencyBlocker.value || codeSelectionBusy.value) return
  submitError.value = ''
  if (runtimeError.value) { submitError.value = runtimeError.value; return }
  const expId = trainingRouteParam(route, 'experimentId')
  if (!expId) {
    submitError.value = t('training_core.jobSubmit.errors.missingExperimentId', '实验 ID 缺失')
    return
  }
  if (!form.value.envPresetVersionId) {
    submitError.value = t('training_core.jobSubmit.validation.envPresetVersionRequired', '请选择环境预设版本')
    return
  }
  const normalizedEntrypoint = normalizeEntrypoint(form.value.entrypoint || '')
  if (!selectedProfileId.value && !normalizedEntrypoint) {
    submitError.value = t('training_core.jobSubmit.validation.entrypointRequired', '请输入入口命令')
    return
  }
  if (!selectedProfileId.value && normalizedEntrypoint.length > 500) {
    submitError.value = t('training_core.jobSubmit.validation.entrypointTooLong', '规范化后的入口命令不能超过 500 个字符')
    return
  }
  if (datasetReferenceError.value) {
    submitError.value = datasetReferenceError.value
    return
  }
  if (resourceError.value || loadingCapacity.value || capacityLoadFailed.value) {
    submitError.value = resourceError.value || (capacityLoadFailed.value ? t('training_core.jobSubmit.validation.capacityError', '无法读取集群资源，请稍后重试') : '')
    return
  }
  if (isCpuMode.value && cpuNodes.value < 1) {
    submitError.value = t('training_core.jobSubmit.validation.cpuUnavailable', '没有可调度 CPU 任务的在线节点')
    return
  }
  if (!isCpuMode.value && !resourceSelection.value.vendor) {
    submitError.value = t('training_core.jobSubmit.validation.gpuVendorRequired', '请选择 GPU 厂商')
    return
  }
  if (resourceSelection.value.manualNodes && !manualNodesReady.value) {
    submitError.value = t('training_core.jobSubmit.resources.nodeSelectionUnavailable', '请选择满足规格的节点。')
    return
  }
  if (!resourceSelection.value.manualNodes && !isCpuMode.value && gpuCapacity.value.maxTotalPerNode < resourceSelection.value.gpuCount) {
    submitError.value = t('training_core.jobSubmit.resources.selectionUnavailable', '当前库存不足以满足所选 GPU 约束')
    return
  }
  submitting.value = true
  try {
    const payload: SubmitJobPayload = {
      idempotency_key: '',
      ...(gitCodeSelection.value ? { code_git_ref: gitCodeSelection.value } : {}),
      name: form.value.name.trim() || undefined,
      dataset_consumption_profile_id: selectedProfileId.value || undefined,
      env_preset_version_id: form.value.envPresetVersionId,
      dataset_version_ids: form.value.selectedDatasetVersionIds,
      gpu_request: resourceSelection.value.kind === 'cpu'
        ? {
          count: 1,
          kind: 'cpu',
          vendor: 'cpu',
          min_memory_gb: 0,
        }
        : {
          count: selectedNodes.value[0]?.gpuCount ?? resourceSelection.value.gpuCount,
          kind: 'gpu',
          vendor: resourceSelection.value.vendor,
          ...(resourceSelection.value.gpuModel ? { model: resourceSelection.value.gpuModel } : {}),
          min_memory_gb: resourceSelection.value.minMemoryGb,
        },
      max_runtime_seconds: maxRuntimeSeconds.value,
      priority: form.value.priority,
      env_vars: buildEnvVars(form.value.envVars),
      secret_refs: form.value.selectedSecretRefs,
      ...(artifactOutputs.value.length ? { outputs: artifactOutputs.value } : {}),
      retry_policy: {
        enabled: Boolean(form.value.autoRetryEnabled),
        max_attempts: form.value.autoRetryEnabled ? Number(form.value.autoRetryMaxAttempts || 1) : 0,
        backoff_seconds: Number(form.value.autoRetryBackoffSeconds || 0),
        failure_types: ['infrastructure'],
      },
      repro_bundle: {
        git_commit_sha: experiment.value?.git_commit_sha || '',
        image_digest: '',
        seed: 0,
      },
    }
    if (selectedNodes.value.length) {
      payload.node_constraint = {
        node_uuids: selectedNodes.value.map(node => node.nodeId),
        ...(!isCpuMode.value && selectedNodes.value.length > 1 ? {
          gpu_counts: Object.fromEntries(selectedNodes.value.map(node => [node.nodeId, node.gpuCount])),
        } : {}),
      }
    }
    const { cpuCores, memoryGib, cpuModel, cpuArchitecture } = resourceSelection.value
    const cpuIdentity = { ...(cpuModel ? { cpu_model: cpuModel } : {}), ...(cpuArchitecture ? { cpu_architecture: cpuArchitecture } : {}) }
    const compute: JobComputeConstraint | undefined = cpuCores !== undefined && memoryGib !== undefined
      ? { cpu_cores: cpuCores, memory_gib: memoryGib, ...cpuIdentity }
      : cpuModel
        ? { cpu_model: cpuModel, ...(cpuArchitecture ? { cpu_architecture: cpuArchitecture } : {}) }
        : cpuArchitecture ? { cpu_architecture: cpuArchitecture } : undefined
    if (storageGib.value) payload.node_constraint = { ...payload.node_constraint, storage_gib: Number(storageGib.value) }
    if (compute) {
      payload.node_constraint = { ...payload.node_constraint, compute }
    }
    if (!selectedProfileId.value) {
      payload.entrypoint = normalizedEntrypoint
      payload.args = buildArgs(form.value.args)
    }
    const fingerprint = JSON.stringify({ expId, ...payload, idempotency_key: '' })
    if (!submitIntent || submitIntent.fingerprint !== fingerprint) {
      submitIntent = { fingerprint, key: 'ui-job-' + crypto.randomUUID() }
    }
    payload.idempotency_key = submitIntent.key

    let resp: SubmitJobResponse | null = null
    for (let attempt = 0; attempt < 20; attempt++) {
      if (disposed || trainingRouteParam(route, 'experimentId') !== expId) return
      try {
        resp = await apiCall<SubmitJobResponse>(
          c => c.post<SubmitJobResponse>(trainingEndpoints.experiments.submitJob(expId), payload), { silent: true },
        )
        break
      } catch (error) {
        if (trainingApiErrorCode(error) !== 'training.code.preparing' || attempt === 19) throw error
        await new Promise(resolve => setTimeout(resolve, 1500))
      }
    }
    const jobId = resp?.job_id
    if (!resp || !jobId || typeof jobId !== 'string' || !/^[a-zA-Z0-9-]+$/.test(jobId)) {
      submitError.value = t('training_core.jobSubmit.errors.submitFailed', '提交失败')
      return
    }
    if (trainingRouteParam(route, 'experimentId') !== expId || disposed) return
    if (resp.state === 'pending_approval_unavailable') showWarning(t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用'))
    else if (resp.state === 'pending_approval') showInfo(t('training_core.jobStates.pendingApproval', '等待审批'))
    else if (resp.state === 'blocked_no_runner') showWarning(t('training_core.jobStates.blockedNoRunner', '等待可用运行环境'))
    else showSuccess(t('training_core.jobSubmit.messages.submitted', '任务已提交'))
    await router.replace(`/plugins/training-core/jobs/${jobId}`)
  } catch (err: unknown) {
    submitError.value = trainingApiErrorMessage(err, t('training_core.jobSubmit.errors.submitFailed', '提交失败'))
  } finally {
    submitting.value = false
  }
}

onMounted(async () => {
  await loadExperiment()
  await Promise.all([loadPresets(), loadDatasets(), loadSecrets(), loadClusterCapacity()])
})
</script>

<style scoped>
.training-job-submit :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.training-job-submit__header {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin: 8px 0 18px;
}

.training-job-submit__back-btn {
  margin-left: -6px;
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}

.training-job-submit__back-btn:hover {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.training-job-submit__heading {
  min-width: 0;
}

.training-job-submit__breadcrumb {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin: 0 0 8px;
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 12px;
}

.training-job-submit__breadcrumb-separator {
  color: rgba(var(--v-theme-on-surface), .35);
}

.training-job-submit__breadcrumb-current {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 650;
}

.training-job-submit__title {
  margin: 0;
  color: rgb(var(--v-theme-on-background));
  font-size: 24px;
  font-weight: 750;
  line-height: 1.2;
}


.training-job-submit__selection-rail {
  overflow: hidden;
}

.training-job-submit__selection-rail-body {
  display: flex;
  align-items: center;
  gap: 22px;
  overflow-x: auto;
  padding-block: 14px;
}

.training-job-submit__selection-item {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 0;
  min-width: 220px;
  color: rgba(var(--v-theme-on-surface), 0.54);
  font-size: 13px;
  white-space: nowrap;
}

.training-job-submit__selection-item .v-icon {
  color: rgba(var(--v-theme-on-surface), 0.4);
}

.training-job-submit__selection-item--ready,
.training-job-submit__selection-item--ready .v-icon {
  color: rgb(var(--v-theme-success));
}

.training-job-submit__selection-item strong {
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
  text-overflow: ellipsis;
}

.training-job-submit__selection-edit {
  flex: 0 0 auto;
  margin-inline-start: auto;
}

.training-job-submit__selection-edit :deep(.v-btn__append) {
  display: none;
}

.training-job-submit__content {
  align-items: start;
  display: grid;
  gap: 18px;
  grid-template-columns: minmax(0, 1fr) minmax(300px, 360px);
}

.training-job-submit__configuration {
  min-width: 0;
}

.training-job-submit__summary-column {
  min-width: 0;
  position: sticky;
  top: 16px;
}

.training-job-submit__section-title {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 18px;
  font-size: 14.5px;
  font-weight: 700;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 16%, rgb(var(--v-theme-surface)));
}

.training-job-submit__section-title > div {
  flex: 1 1 auto;
  min-width: 0;
}

.training-job-submit__card {
  border-radius: var(--sm-radius, 8px);
  overflow: hidden;
}

.training-job-submit__card > :deep(.v-card-text) {
  padding: 18px;
}

.training-job-submit__advanced-panel {
  border: 1px solid rgba(var(--v-border-color), .2);
  border-radius: 8px;
  overflow: hidden;
}

.training-job-submit__subblock {
  display: flex;
  flex-direction: column;
}

.training-job-submit__entrypoint-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}

.training-job-submit__entrypoint-presets {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.training-job-submit__entrypoint-editor {
  width: 100%;
}

.training-job-submit__entrypoint-meta {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-top: 6px;
}

.training-job-submit__entrypoint-counter {
  flex-shrink: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.56);
}

.training-job-submit__crumb-link {
  background: transparent;
  border: 0;
  color: rgba(var(--v-theme-on-surface), 0.68);
  cursor: pointer;
  font: inherit;
  padding: 0;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-job-submit__crumb-link:hover {
  color: rgb(var(--v-theme-primary));
}

.training-job-submit__entrypoint-chip {
  border-radius: var(--sm-radius, 8px) !important;
  cursor: pointer;
}

.training-job-submit__runtime {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.training-job-submit__runtime-input {
  flex: 0 0 96px;
  max-width: 112px;
  min-width: 84px;
}

.training-job-submit__runtime :deep(.v-btn-toggle) {
  height: 40px;
  min-height: 40px;
  flex: 0 0 auto;
  max-width: 100%;
  overflow: hidden;
  border-radius: var(--sm-radius, 8px) !important;
}

.training-job-submit__runtime :deep(.v-btn-toggle > .v-btn) {
  height: 100%;
  min-width: 0 !important;
  padding-inline: 12px !important;
  font-size: 13px;
  letter-spacing: 0;
}

.training-job-submit__runtime-presets {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.training-job-submit__runtime-preset {
  border-radius: var(--sm-radius, 8px) !important;
  font-weight: 500;
  letter-spacing: 0;
}

.training-job-submit__runtime-presets {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.training-job-submit__actions {
  position: sticky;
  bottom: 0;
  z-index: 3;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 16px;
  padding: 12px 16px;
  background: rgb(var(--v-theme-background));
  border-top: 1px solid rgba(var(--v-border-color), 0.2);
}

.training-job-submit__actions-cancel,
.training-job-submit__actions-submit,
.training-job-submit :deep(.training-job-submit-summary__submit-btn) {
  border-radius: var(--sm-radius, 8px) !important;
  font-weight: 500;
  letter-spacing: 0;
}

/* 禁用按钮不接收指针事件，tooltip 需要一层可悬停的包装。 */
.training-job-submit__actions-submit-wrap {
  display: inline-flex;
}

.training-job-submit__blocker-list ul {
  margin: 0;
  padding-inline-start: 18px;
}

.training-job-submit__blocker-list li {
  line-height: 1.5;
}

@media (min-width: 1280px) {
  .training-job-submit__actions {
    position: static;
    justify-content: space-between;
    padding: 12px 0 4px;
    background: transparent;
    border-top: 1px solid rgba(var(--v-border-color), 0.14);
  }

  .training-job-submit__actions-submit {
    display: none;
  }
}

@media (max-width: 600px) {
  .training-job-submit__runtime {
    flex-direction: column;
    align-items: stretch;
  }

  .training-job-submit__runtime-input {
    flex: 1 1 auto;
    max-width: none;
  }

  .training-job-submit__selection-rail-body {
    align-items: flex-start;
    flex-direction: column;
    gap: 0;
    padding-block: 4px;
  }

  .training-job-submit__selection-item {
    min-width: 0;
    width: 100%;
    padding-block: 11px;
    border-bottom: 1px solid rgba(var(--v-border-color), 0.18);
  }

  .training-job-submit__selection-item:last-child {
    border-bottom: 0;
  }

  .training-job-submit__selection-edit :deep(.v-btn__append) {
    display: inline-flex;
  }

  .training-job-submit__runtime :deep(.v-btn-toggle),
  .training-job-submit__actions :deep(.v-btn) {
    width: 100%;
  }

  .training-job-submit__runtime :deep(.v-btn-toggle) {
    display: flex;
    width: 100%;
  }

  .training-job-submit__runtime :deep(.v-btn-toggle > .v-btn) {
    flex: 1 1 0;
    min-width: 0;
    width: auto;
  }

  .training-job-submit__actions {
    align-items: stretch;
    flex-direction: column;
  }

  .training-job-submit__actions :deep(.v-btn) {
    width: 100%;
  }

  .training-job-submit__actions > div:last-child :deep(.v-btn) {
    width: 100%;
  }
}

@media (max-width: 1279px) {
  .training-job-submit__content {
    grid-template-columns: minmax(0, 1fr);
  }

  .training-job-submit__summary-column {
    position: static;
  }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
