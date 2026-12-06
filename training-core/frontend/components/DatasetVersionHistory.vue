<template>
  <section class="version-history" :class="{ 'version-history--compact': compact }" :aria-label="t('training_core.datasetVersionHistory.ariaLabel', '版本历史')">
    <div class="version-history__heading">
      <div>
        <h2 class="version-history__title">{{ t('training_core.datasetVersionHistory.title', '版本历史') }}</h2>
      </div>
      <v-btn icon="mdi-refresh" size="small" variant="text" :loading="loading" :title="t('training_core.common.actions.refresh', '刷新')" @click="$emit('refresh')" />
    </div>

    <div v-if="loading" class="version-history__state">
      <v-progress-circular indeterminate size="22" color="primary" />
      <span>{{ t('training_core.datasetVersionHistory.loading', '正在加载版本...') }}</span>
    </div>
    <v-alert v-else-if="error" type="error" variant="tonal" density="compact" class="mb-3">
      {{ error }}
    </v-alert>
    <div v-else-if="versions.length === 0" class="version-history__state">
      <v-icon size="22" class="text-medium-emphasis">mdi-package-variant</v-icon>
      <span>{{ t('training_core.datasetVersionHistory.empty', '此数据集还没有版本') }}</span>
    </div>
    <div v-else class="version-history__table-wrap">
    <v-table density="compact" class="version-history__table">
      <thead>
        <tr>
          <th>{{ t('training_core.datasetVersionHistory.headers.version', '版本') }}</th>
          <th>{{ t('training_core.datasetVersionHistory.headers.createdAt', '创建时间') }}</th>
          <th>{{ t('training_core.datasetVersionHistory.headers.createdBy', '创建者') }}</th>
          <th>{{ t('training_core.datasetVersionHistory.headers.sampleCount', '样本数') }}</th>
          <th class="text-end">{{ t('training_core.datasetVersionHistory.headers.actions', '操作') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="version in versions" :key="version.id" class="version-history__row">
          <td>
            <div class="d-flex align-center ga-1">
              <span class="version-history__version">{{ version.version }}</span>
              <v-chip v-if="version.id === latestVersionId" size="x-small" color="primary" variant="tonal">{{ t('training_core.datasetVersionHistory.latest', '最新') }}</v-chip>
            </div>
          </td>
          <td class="version-history__cell-muted">{{ formatDateTime(version.created_at) }}</td>
          <td class="version-history__cell-muted">{{ version.created_by_name || t('training_core.common.empty', '-') }}</td>
          <td class="version-history__cell-muted">{{ formatSampleCount(version.sample_count) }}</td>
          <td>
            <div class="d-flex align-center justify-end ga-1">
              <v-btn size="x-small" variant="text" color="primary" class="version-history__action-btn" :title="t('training_core.datasetVersionHistory.actions.browseFiles', '浏览该版本文件')" @click="browseVersion(version)">
                <v-icon size="15">mdi-folder-open-outline</v-icon>
                <span class="version-history__action-label">{{ t('training_core.datasetVersionHistory.actions.browseFiles', '浏览文件') }}</span>
              </v-btn>
              <v-tooltip :text="canCompare ? t('training_core.datasetVersionHistory.actions.compare', '版本对比') : t('training_core.datasetVersionHistory.compareDisabledHint', '至少需要两个版本才能对比')" location="top">
                <template #activator="{ props }">
                  <v-btn v-bind="props" size="x-small" variant="text" color="primary" class="version-history__action-btn" :disabled="!canCompare" @click="compareVersion(version)">
                    <v-icon size="15">mdi-compare</v-icon>
                    <span class="version-history__action-label">{{ t('training_core.datasetVersionHistory.actions.compare', '对比') }}</span>
                  </v-btn>
                </template>
              </v-tooltip>
            </div>
          </td>
        </tr>
      </tbody>
    </v-table>
    </div>

    <div v-if="versions.length" class="version-history__mobile-list">
      <article v-for="version in versions" :key="`mobile-${version.id}`" class="version-history__mobile-item">
        <div class="d-flex align-center justify-space-between ga-2">
          <div class="d-flex align-center ga-1 min-w-0">
            <span class="version-history__version">{{ version.version }}</span>
            <v-chip v-if="version.id === latestVersionId" size="x-small" color="primary" variant="tonal">{{ t('training_core.datasetVersionHistory.latest', '最新') }}</v-chip>
          </div>
          <span class="version-history__cell-muted">{{ formatSampleCount(version.sample_count) }} {{ t('training_core.datasetVersionHistory.headers.sampleCount', '样本数') }}</span>
        </div>
        <div class="version-history__mobile-meta">
          <span>{{ formatDateTime(version.created_at) }}</span>
          <span>{{ version.created_by_name || t('training_core.common.empty', '-') }}</span>
        </div>
        <div class="version-history__mobile-actions">
          <v-btn size="small" variant="outlined" color="primary" prepend-icon="mdi-folder-open-outline" @click="browseVersion(version)">{{ t('training_core.datasetVersionHistory.actions.browseFiles', '浏览文件') }}</v-btn>
          <v-btn size="small" variant="outlined" color="primary" prepend-icon="mdi-compare" :disabled="!canCompare" @click="compareVersion(version)">{{ t('training_core.datasetVersionHistory.actions.compare', '对比') }}</v-btn>
        </div>
      </article>
    </div>

    <div v-if="versions.length > 0" class="version-history__footer">
      <button type="button" class="version-history__footer-link" @click="$emit('view-all')">
        <span>{{ t('training_core.datasetVersionHistory.viewAll', '查看全部版本') }}</span>
        <v-icon size="16">mdi-chevron-right</v-icon>
      </button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatDateTime } from '../composables/useFormatting.ts'

interface VersionHistoryItem {
  id: string
  version: string
  created_at?: string | null
  created_by_name?: string
  file_count?: number
  sample_count?: number | null
}

const props = defineProps<{
  datasetId: string
  projectId: string
  versions: VersionHistoryItem[]
  latestVersionId: string
  loading: boolean
  error?: string
  compact?: boolean
}>()

defineEmits<{
  (event: 'refresh'): void
  (event: 'view-all'): void
}>()

const { t } = useTrainingI18n()
const router = useRouter()

const canCompare = computed(() => props.versions.length >= 2)

function formatSampleCount(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isInteger(value) || value < 0) {
    return t('training_core.datasetVersionHistory.sampleCountUnavailable', '未统计')
  }
  return new Intl.NumberFormat().format(value)
}

function browseVersion(version: VersionHistoryItem): void {
  if (!props.datasetId) return
  void router.push({
    path: `/plugins/training-core/datasets/${props.datasetId}/resources`,
    query: { projectId: props.projectId, versionId: version.id },
  })
}

function compareVersion(version: VersionHistoryItem): void {
  if (!props.datasetId || !canCompare.value) return
  void router.push({
    path: `/plugins/training-core/datasets/${props.datasetId}/compare`,
    query: { projectId: props.projectId, versionId: version.id },
  })
}
</script>

<style scoped>
.version-history {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.version-history__heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}

.version-history__title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.version-history__state {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 120px;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.version-history__table {
  background: transparent !important;
  width: 100%;
  min-width: 0;
  table-layout: fixed;
}

.version-history__table-wrap {
  overflow-x: auto;
}

.version-history__table :deep(th) {
  height: 34px;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.54);
  border-bottom: 1px solid rgba(var(--v-border-color), 0.08) !important;
  white-space: nowrap;
}

.version-history__table :deep(td) {
  height: 44px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.04) !important;
  font-size: 13px;
}

.version-history__table :deep(th:nth-child(1)) { width: 68px; }
.version-history__table :deep(th:nth-child(2)) { width: 112px; }
.version-history__table :deep(th:nth-child(3)) { width: 92px; }
.version-history__table :deep(th:nth-child(4)) { width: 70px; }
.version-history__table :deep(th:nth-child(5)) { width: 128px; }

.version-history__table :deep(td) {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.version-history__row:hover {
  background: rgba(var(--v-theme-primary), 0.04) !important;
}

.version-history__version {
  font-size: 13px;
  font-weight: 600;
  color: rgb(var(--v-theme-primary));
}

.version-history__cell-muted {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  white-space: nowrap;
}

.version-history__footer {
  border-top: 1px solid rgba(var(--v-border-color), 0.08);
  margin-top: 4px;
}

.version-history__footer-link {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  border: 0;
  background: transparent;
  padding: 12px 4px;
  font-size: 13px;
  font-weight: 500;
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
}

.version-history__footer-link:hover {
  background: rgba(var(--v-theme-primary), 0.04);
}

.version-history__mobile-list {
  display: none;
}

.version-history__mobile-item {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 0;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.08);
}

.version-history__mobile-item:last-child {
  border-bottom: 0;
}

.version-history__mobile-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
}

.version-history__mobile-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

@media (min-width: 600px) and (max-width: 1499px) {
  .version-history__table :deep(th),
  .version-history__table :deep(td) {
    padding-inline: 8px !important;
  }

  .version-history__table :deep(th:first-child),
  .version-history__table :deep(td:first-child) {
    padding-left: 16px !important;
  }

  .version-history__table :deep(th:last-child),
  .version-history__table :deep(td:last-child) {
    padding-right: 16px !important;
  }

  .version-history__table :deep(th:nth-child(3)),
  .version-history__table :deep(td:nth-child(3)) {
    display: none;
  }

  .version-history__table :deep(th:nth-child(1)) { width: 64px; }
  .version-history__table :deep(th:nth-child(2)) { width: 118px; }
  .version-history__table :deep(th:nth-child(4)) { width: 54px; }
  .version-history__table :deep(th:nth-child(5)) { width: 118px; }
  .version-history__table :deep(.version-history__action-label) {
    display: none;
  }
  .version-history__table :deep(.version-history__action-btn) {
    width: 32px;
    min-width: 32px;
    padding-inline: 0;
  }
}

.version-history--compact .version-history__heading {
  align-items: center;
  margin-bottom: 10px;
}

.version-history--compact .version-history__footer {
  margin-top: 6px;
}

.version-history--compact .version-history__footer-link {
  padding: 10px 4px 2px;
}

.version-history--compact .version-history__table-wrap {
  display: none;
}

.version-history--compact .version-history__mobile-list {
  display: block;
}

.version-history--compact .version-history__mobile-actions .v-btn {
  flex: 1 1 0;
  min-width: 0;
}

@media (max-width: 599px) {
  .version-history__table-wrap {
    display: none;
  }

  .version-history__mobile-list {
    display: block;
  }

  .version-history__mobile-actions .v-btn {
    flex: 1 1 0;
    min-width: 0;
  }
}
</style>
