<script setup lang="ts">
import { cvatProjectSettingsUrl } from './composables/cvatProjectSettings.ts'
import { computed, ref, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { useCvatApi } from './composables/useCvatApi.ts'
import { useCvatI18n } from './composables/useCvatI18n.ts'
import { useCvatImportDetail } from './composables/useCvatImportDetail.ts'
import CvatImportLifecycle from './components/CvatImportLifecycle.vue'
import CvatImportRunFacts from './components/CvatImportRunFacts.vue'

const props = defineProps<{ projectId: string; importRunId: string }>()
const { notify } = useCvatApi()
const { t } = useCvatI18n()
const { width } = useDisplay()
const projectId = computed(() => props.projectId)
const importRunId = computed(() => props.importRunId)
const { run, loadingNow, loadError, refreshError, cancelConfirmDialog, actionBusy, actionError,
  statusMeta, terminal, canCancel, canRetry, refreshNow, requestCancel, cancel, retry } = useCvatImportDetail(projectId, importRunId)
const factsDrawerOpen = ref(false)
const isNarrowPhone = computed(() => width.value <= 700)
const recordsUrl = computed(() => `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports`)
const connectionsUrl = computed(() => cvatProjectSettingsUrl(projectId.value))
watch([projectId, importRunId], () => { factsDrawerOpen.value = false })

async function copyDatasetVersionId(): Promise<void> {
  const versionId = run.value?.dataset_version_id
  if (!versionId) return
  try {
    await navigator.clipboard.writeText(versionId)
    notify(t('training_cvat.detail.messages.versionCopied', '数据集版本 ID 已复制'), 'success')
  } catch {
    notify(t('training_cvat.detail.messages.copyFailed', '无法复制数据集版本 ID，请在数据集页面选择版本'), 'warning')
  }
}

</script>

<template>
  <v-container fluid class="cvat-detail pa-0">
    <header class="cvat-page-header mb-6">
      <div>
        <h1 class="text-h4 mb-0">{{ run?.dataset_name || (loadError ? t('training_cvat.detail.loadError.title', '无法读取导入任务') : t('training_cvat.detail.loadingTitle', '正在读取导入任务')) }}</h1>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn variant="text" prepend-icon="mdi-arrow-left" :to="recordsUrl">{{ t('training_cvat.common.actions.backToRecords', '返回导入记录') }}</v-btn>
        <v-btn v-if="run && !isNarrowPhone" variant="outlined" prepend-icon="mdi-information-outline" @click="factsDrawerOpen = true">
          {{ t('training_cvat.detail.actions.viewImportContents', '查看导入内容') }}
        </v-btn>
        <v-btn variant="tonal" prepend-icon="mdi-refresh" :loading="loadingNow" @click="refreshNow">{{ t('training_cvat.common.actions.refreshStatus', '刷新状态') }}</v-btn>
      </div>
    </header>

    <v-alert v-if="refreshError && run" type="warning" variant="tonal" class="mb-4" role="status">
      <div class="font-weight-medium">{{ t('training_cvat.detail.refreshError.title', '暂时无法更新最新状态') }}</div>
      <div class="text-body-2 mb-3">{{ t('training_cvat.detail.refreshError.description', '刷新失败，网络错误') }}</div>
      <v-btn variant="outlined" color="warning" prepend-icon="mdi-refresh" :loading="loadingNow" @click="refreshNow">
        {{ t('training_cvat.detail.refreshError.retry', '重新获取状态') }}
      </v-btn>
    </v-alert>

    <v-alert v-if="actionError" type="warning" variant="tonal" class="mb-4" role="alert">
      <div class="font-weight-medium">{{ t('training_cvat.detail.actionError.title', '操作没有完成') }}</div>
      <div class="text-body-2 mb-3">
        {{ actionError === 'cancel'
          ? t('training_cvat.detail.actionError.cancelDescription', '取消请求未完成，请刷新状态或重试。')
          : t('training_cvat.detail.actionError.retryDescription', '重试请求未完成，请刷新状态或重试。') }}
      </div>
      <v-btn v-if="actionError === 'cancel' && canCancel" variant="outlined" color="warning" prepend-icon="mdi-cancel" :disabled="Boolean(actionBusy)" @click="requestCancel">
        {{ t('training_cvat.detail.actionError.retryCancel', '再次尝试取消') }}
      </v-btn>
      <v-btn v-else-if="actionError === 'retry' && canRetry" variant="outlined" color="warning" prepend-icon="mdi-refresh" :loading="actionBusy === 'retry'" :disabled="Boolean(actionBusy)" @click="retry">
        {{ t('training_cvat.detail.actionError.retryImport', '再次尝试重试') }}
      </v-btn>
    </v-alert>

    <v-skeleton-loader v-if="!run && !loadError" type="article, actions" />

    <v-card v-else-if="loadError" variant="outlined" class="cvat-state-card" role="alert">
      <v-card-text class="pa-6 text-center">
        <v-icon icon="mdi-file-alert-outline" color="error" size="44" class="mb-3" />
        <h2 class="text-h6 mb-2">{{ t('training_cvat.detail.loadError.title', '无法读取导入任务') }}</h2>
        <p class="text-body-2 text-medium-emphasis mb-5">{{ t('training_cvat.detail.loadError.description', '导入记录不存在或当前不可访问。') }}</p>
        <div class="d-flex flex-wrap justify-center ga-2">
          <v-btn variant="text" prepend-icon="mdi-arrow-left" :to="recordsUrl">{{ t('training_cvat.common.actions.backToRecords', '返回导入记录') }}</v-btn>
          <v-btn color="primary" variant="tonal" prepend-icon="mdi-refresh" :loading="loadingNow" @click="refreshNow">{{ t('training_cvat.detail.loadError.retry', '重新读取') }}</v-btn>
        </div>
      </v-card-text>
    </v-card>

    <template v-else-if="run">
      <main class="cvat-detail__main-column">
      <v-card variant="outlined" class="mb-6 cvat-status-card">
        <v-card-text class="pa-5">
          <div class="cvat-status-heading mb-4">
            <v-avatar :color="statusMeta.color" size="48" variant="tonal">
              <v-icon :icon="statusMeta.icon" />
            </v-avatar>
            <div>
              <div class="d-flex flex-wrap align-center ga-2">
                <h2 class="text-h6">{{ statusMeta.label }}</h2>
                <v-chip :color="statusMeta.color" size="small" variant="tonal">{{ run.progress }}%</v-chip>
              </div>
              <p class="text-body-2 text-medium-emphasis mb-0">{{ statusMeta.description }}</p>
            </div>
          </div>

          <v-progress-linear
            :model-value="run.progress"
            :color="statusMeta.color"
            height="10"
            rounded
            :aria-label="t('training_cvat.detail.progressAria', '导入进度 {progress}%', { progress: run.progress })"
          />

          <CvatImportLifecycle :run="run" class="mt-5" />

          <v-alert v-if="!terminal" type="info" variant="tonal" class="mt-4" density="comfortable">
            {{ t('training_cvat.detail.backgroundRefreshHint', '导入在后台继续，可随时离开页面。') }}
          </v-alert>

        </v-card-text>

        <template v-if="canCancel">
          <v-divider />
          <v-card-actions class="pa-4 cvat-status-actions justify-center">
            <v-btn color="warning" variant="tonal" prepend-icon="mdi-cancel" :loading="actionBusy === 'cancel'" :disabled="Boolean(actionBusy)" @click="requestCancel">{{ t('training_cvat.detail.actions.cancelImport', '取消导入') }}</v-btn>
          </v-card-actions>
        </template>
      </v-card>

      <v-card v-if="run.status === 'failed'" variant="outlined" class="mb-6 cvat-error-card">
        <v-card-text class="pa-5">
          <div class="d-flex align-start ga-3 mb-4">
            <v-icon icon="mdi-alert-circle-outline" color="error" size="32" />
            <div>
              <h2 class="text-h6 mb-0">{{ t('training_cvat.detail.failed.title', '导入失败') }}</h2>
            </div>
          </div>

          <v-sheet class="cvat-error-summary pa-4 mb-4" rounded="lg">
            <h3 class="text-subtitle-1 mb-1">{{ t('training_cvat.detail.failed.whatHappened', '发生了什么') }}</h3>
            <p class="text-body-2 mb-0">{{ run.error_summary || t('training_cvat.detail.failed.defaultError', '后台处理失败，请重试。') }}</p>
            <div v-if="run.error_code" class="text-caption text-medium-emphasis mt-2">
              {{ t('training_cvat.detail.failed.errorCode', '错误标识：{code}', { code: run.error_code }) }}
            </div>
          </v-sheet>

          <h3 class="text-subtitle-1 mb-2">{{ t('training_cvat.detail.failed.nextSteps', '下一步怎么做') }}</h3>
          <p class="text-body-2 text-medium-emphasis mb-4">
            {{ t('training_cvat.detail.failed.nextStepsHint', '请检查 CVAT 连接与源数据状态后重新导入。') }}
          </p>
          <div class="d-flex flex-wrap ga-2">
            <v-btn variant="tonal" prepend-icon="mdi-connection" :to="connectionsUrl">{{ t('training_cvat.detail.actions.checkConnection', '检查 CVAT 连接') }}</v-btn>
            <v-btn v-if="canRetry" color="primary" prepend-icon="mdi-refresh" :loading="actionBusy === 'retry'" :disabled="Boolean(actionBusy)" @click="retry">{{ t('training_cvat.detail.actions.retryImport', '重试导入') }}</v-btn>
          </div>
        </v-card-text>
      </v-card>

      <v-card v-if="run.status === 'completed'" variant="outlined" class="mb-6 cvat-success-card">
        <v-card-text class="pa-5">
          <div class="d-flex align-start ga-3 mb-4">
            <v-icon icon="mdi-check-circle-outline" color="success" size="36" />
            <div>
              <h2 class="text-h6 mb-0">{{ t('training_cvat.detail.completed.title', '数据集已准备好') }}</h2>
            </div>
          </div>

          <v-alert type="info" variant="tonal" class="mb-4">
            {{ t('training_cvat.detail.completed.trainingHint', '可在训练任务提交页选择此数据集版本，或复制版本 ID 使用。') }}
          </v-alert>

          <v-btn
            v-if="run.dataset_version_id"
            variant="tonal"
            prepend-icon="mdi-content-copy"
            @click="copyDatasetVersionId"
          >
            {{ t('training_cvat.detail.actions.copyDatasetVersion', '复制数据集版本 ID') }}
          </v-btn>
        </v-card-text>
      </v-card>

      </main>

      <section v-if="isNarrowPhone" class="cvat-detail__mobile-facts" :aria-label="t('training_cvat.detail.sidebar.factsTitle', '导入内容')">
          <v-card variant="outlined" class="cvat-detail__facts-card mb-4">
            <v-card-item>
              <v-card-title class="text-subtitle-1">{{ t('training_cvat.detail.sidebar.factsTitle', '导入内容') }}</v-card-title>
            </v-card-item>
            <v-card-text>
              <CvatImportRunFacts :run="run" />
            </v-card-text>
          </v-card>

          <v-card variant="outlined" class="cvat-detail__result-card">
            <v-card-item>
              <v-card-title class="text-subtitle-1">{{ t('training_cvat.detail.sidebar.resultTitle', '数据集结果') }}</v-card-title>
            </v-card-item>
            <v-card-text>
              <v-alert v-if="run.dataset_version_id" type="success" variant="tonal" density="comfortable">
                {{ t('training_cvat.detail.sidebar.versionReady', '已创建新的数据集版本。') }}
              </v-alert>
              <v-alert v-else type="info" variant="tonal" density="comfortable">
                {{ t('training_cvat.detail.sidebar.versionPending', '导入完成后才会生成数据集版本。') }}
              </v-alert>
              <v-btn v-if="run.dataset_version_id" class="mt-3" block variant="tonal" prepend-icon="mdi-content-copy" @click="copyDatasetVersionId">
                {{ t('training_cvat.detail.actions.copyDatasetVersion', '复制数据集 ID') }}
              </v-btn>
            </v-card-text>
          </v-card>
      </section>

      <v-navigation-drawer
        v-if="run && !isNarrowPhone"
        v-model="factsDrawerOpen"
        location="right"
        temporary
        width="440"
        class="cvat-detail__facts-drawer"
        :aria-label="t('training_cvat.detail.sidebar.factsTitle', '导入内容')"
      >
        <div class="d-flex align-center justify-space-between ga-2 pa-4">
          <div>
            <h2 class="text-h6">{{ t('training_cvat.detail.sidebar.factsTitle', '导入内容') }}</h2>
          </div>
          <v-btn
            icon="mdi-close"
            variant="text"
            :aria-label="t('training_cvat.detail.sidebar.closeAria', '关闭导入内容')"
            @click="factsDrawerOpen = false"
          />
        </div>
        <v-divider />
        <div class="pa-4">
          <section class="cvat-detail__facts-section mb-4">
            <CvatImportRunFacts :run="run" />
          </section>

          <v-divider class="my-4" />

          <section class="cvat-detail__result-section">
            <h3 class="text-subtitle-1 mb-3">{{ t('training_cvat.detail.sidebar.resultTitle', '数据集结果') }}</h3>
            <v-alert v-if="run.dataset_version_id" type="success" variant="tonal" density="comfortable">
              {{ t('training_cvat.detail.sidebar.versionReady', '已创建数据集版本。') }}
            </v-alert>
            <v-alert v-else type="info" variant="tonal" density="comfortable">
              {{ t('training_cvat.detail.sidebar.versionPending', '导入完成后才会生成数据集版本。') }}
            </v-alert>
            <v-btn v-if="run.dataset_version_id" class="mt-3" block variant="tonal" prepend-icon="mdi-content-copy" @click="copyDatasetVersionId">
              {{ t('training_cvat.detail.actions.copyDatasetVersion', '复制数据集版本 ID') }}
            </v-btn>
          </section>
        </div>
      </v-navigation-drawer>

    </template>

    <v-dialog v-model="cancelConfirmDialog" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_cvat.detail.cancelDialog.title', '取消导入') }}</v-card-title>
        <v-card-text>{{ t('training_cvat.detail.cancelDialog.body', '确定取消这次导入吗？已创建的临时内容会被清理，不会生成数据集版本。') }}</v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn :disabled="loadingNow || Boolean(actionBusy)" @click="cancelConfirmDialog = false">{{ t('training_cvat.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="warning" :loading="actionBusy === 'cancel'" :disabled="Boolean(actionBusy)" @click="cancel">{{ t('training_cvat.detail.actions.confirmCancel', '确认取消导入') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<style scoped>
.cvat-detail {
  width: min(100%, var(--sm-page-max-width, 1600px));
  margin-inline: auto;
}

.cvat-detail__main-column {
  min-width: 0;
}

.cvat-detail__mobile-facts {
  margin-top: 16px;
}

.cvat-detail__facts-card,
.cvat-detail__result-card {
  background: rgb(var(--v-theme-surface));
}

.cvat-detail :deep(.v-btn) {
  min-height: 44px;
}

.cvat-detail :deep(.v-btn__content) {
  text-transform: none;
}

.cvat-page-header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
}
.cvat-page-header > div:first-child { flex: 1 1 420px; min-width: 0; }
.cvat-page-header > div:last-child { flex: 0 1 auto; max-width: 100%; }
.cvat-page-header h1 { overflow-wrap: anywhere; }

.cvat-status-heading {
  display: flex;
  align-items: center;
  gap: 16px;
}

.cvat-error-card {
  border-color: rgba(var(--v-theme-error), 0.38);
}

.cvat-error-summary {
  background: rgba(var(--v-theme-error), 0.08);
}

.cvat-success-card {
  border-color: rgba(var(--v-theme-success), 0.38);
}

.cvat-state-card {
  background: rgb(var(--v-theme-surface));
}

.cvat-detail__facts-drawer :deep(.v-navigation-drawer__content) {
  background: rgb(var(--v-theme-surface));
}


@media (max-width: 599px) {
  .cvat-page-header,
  .cvat-status-heading {
    align-items: flex-start;
    flex-direction: column;
  }

  .cvat-page-header :deep(.v-btn) {
    width: 100%;
  }

  .cvat-status-actions {
    justify-content: center;
  }

  .cvat-error-card :deep(.v-btn),
  .cvat-success-card :deep(.v-btn) {
    width: 100%;
  }

  .cvat-technical-list > div {
    grid-template-columns: 1fr;
    gap: 2px;
  }
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
