<template>
  <div class="dataset-versions-container">
    <section class="dataset-versions">
      <header class="dataset-versions__header">
        <div class="dataset-versions__title-wrap">
          <v-icon color="primary" size="18">mdi-history</v-icon>
          <h3 class="dataset-versions__title">{{ t('training_core.datasetVersionHistory.title', '版本历史') }}</h3>
          <span class="dataset-versions__pill">{{ loading || loadError ? emptyText : versions.length }}</span>
        </div>
        <v-btn
          icon="mdi-refresh"
          size="small"
          variant="text"
          rounded="lg"
          :loading="loading"
          :title="t('training_core.common.actions.refresh', '刷新')"
          :aria-label="t('training_core.common.actions.refresh', '刷新')"
          @click="load"
        />
      </header>

      <div v-if="!loading && !loadError && props.highlightVersionId && !versions.some(v => isHighlightedVersion(v.id))" class="dataset-versions__body">
        <v-alert type="warning" variant="tonal" density="compact">
          {{ t('training_core.datasetVersions.errors.linkUnavailable', '指定版本不存在或无权访问。') }}
        </v-alert>
      </div>
      <div v-if="loading" class="dataset-versions__body">
        <div class="dataset-versions__empty">
          <v-progress-circular indeterminate size="22" width="2" color="primary" />
          <span>{{ t('training_core.datasetVersions.loading', '正在加载版本数据...') }}</span>
        </div>
      </div>
      <div v-else-if="loadError" class="dataset-versions__body">
        <v-alert type="error" variant="tonal" density="compact">
          {{ loadError }}
          <template #append><v-btn variant="text" size="small" @click="load">{{ t('training_core.common.actions.retry') }}</v-btn></template>
        </v-alert>
      </div>
      <div v-else-if="versions.length === 0" class="dataset-versions__body">
        <div class="dataset-versions__empty">
          <span class="dataset-versions__empty-icon" aria-hidden="true">
            <v-icon icon="mdi-package-variant" size="22" color="primary" />
          </span>
          <p class="dataset-versions__empty-text">{{ t('training_core.datasetVersions.empty', '此数据集还没有版本数据') }}</p>
        </div>
      </div>
      <v-table v-else density="comfortable" class="versions-table">
        <thead>
          <tr>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.version', '版本') }}</th>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.branch', '分支') }}</th>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.size', '大小') }}</th>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.fileCount', '文件数') }}</th>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.contentHash', '内容哈希') }}</th>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.createdAt', '创建时间') }}</th>
            <th class="font-weight-bold">{{ t('training_core.datasetVersions.headers.createdBy', '创建者') }}</th>
            <th class="text-end font-weight-bold">{{ t('training_core.datasetVersions.headers.actions', '操作') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="v in versions"
            :key="v.id"
            :class="{ 'versions-table__row--highlighted': isHighlightedVersion(v.id) }"
            :data-highlighted="isHighlightedVersion(v.id) ? 'true' : undefined"
          >
            <td>
              <div class="d-flex align-center ga-1">
                <v-chip size="small" color="primary" :variant="isHighlightedVersion(v.id) ? 'flat' : 'outlined'" class="font-weight-semibold version-chip">
                  {{ v.version }}
                </v-chip>
                <v-chip
                  v-if="isHighlightedVersion(v.id)"
                  size="x-small"
                  color="primary"
                  variant="tonal"
                >{{ t('training_core.datasetVersions.highlighted', '当前定位') }}</v-chip>
                <v-chip
                  v-for="t in getVersionTags(v.id)"
                  :key="t.id"
                  size="x-small"
                  color="secondary"
                  variant="tonal"
                  prepend-icon="mdi-tag"
                >{{ t.name }}</v-chip>
              </div>
            </td>
            <td>
              <div class="d-flex align-center ga-1">
                <v-icon v-if="isBranchLocked(v.branch_id)" size="small" color="warning">mdi-lock</v-icon>
                <v-icon v-else size="small" color="secondary">mdi-source-branch</v-icon>
                <span class="text-caption">{{ getBranchName(v.branch_id) }}</span>
              </div>
            </td>
            <td class="text-body-2 font-weight-medium">{{ formatSize(v.total_size_bytes) }}</td>
            <td class="text-body-2 font-weight-medium">{{ v.file_count ?? emptyText }}</td>
            <td>
              <div class="d-flex align-center ga-1 hash-container">
                <code class="text-caption hash-code">{{ shortHash(v.content_hash) }}</code>
                <v-tooltip :text="t('training_core.datasetVersions.tooltips.copyHash', '复制完整 Hash')" location="top">
                  <template #activator="{ props }">
                    <v-btn
                      v-bind="props"
                      icon="mdi-content-copy"
                      size="x-small"
                      variant="text"
                      color="secondary"
                      class="copy-hash-btn"
                      @click="copyHash(v.content_hash)"
                    />
                  </template>
                </v-tooltip>
              </div>
            </td>
            <td class="text-body-2 text-medium-emphasis">{{ formatTime(v.created_at) }}</td>
            <td class="text-body-2 text-medium-emphasis">{{ v.created_by_name || emptyText }}</td>
            <td class="text-end">
              <div class="d-flex align-center justify-end ga-1">
                <v-tooltip v-if="externalImportReference(v.source_uri)" :text="t('training_core.datasetDetail.importSource.title', '导入来源')" location="top">
                  <template #activator="{ props: tipProps }"><v-btn v-bind="tipProps" icon size="small" variant="text" @click="originVersionId = v.id; originOpen = true"><v-icon>mdi-cloud-download-outline</v-icon></v-btn></template>
                </v-tooltip>
                <v-tooltip :text="t('training_core.datasetVersions.tooltips.browseFiles', '浏览文件')" location="top">
                  <template #activator="{ props }">
                    <v-btn v-bind="props" icon size="small" variant="text" color="primary" @click="browseVersion(v)">
                      <v-icon>mdi-folder-open-outline</v-icon>
                    </v-btn>
                  </template>
                </v-tooltip>
                <v-tooltip :text="versions.length >= 2 ? t('training_core.datasetVersions.tooltips.compare', '版本对比') : t('training_core.datasetVersions.tooltips.compareDisabled', '至少需要两个版本才能对比')" location="top">
                  <template #activator="{ props }">
                    <v-btn v-bind="props" icon size="small" variant="text" color="secondary" :disabled="versions.length < 2" @click="diffVersion(v)">
                      <v-icon>mdi-compare</v-icon>
                    </v-btn>
                  </template>
                </v-tooltip>
              </div>
            </td>
          </tr>
        </tbody>
      </v-table>
    </section>
    <v-dialog v-model="originOpen" max-width="560">
      <v-card>
        <v-card-title>{{ t('training_core.datasetDetail.importSource.title', '导入来源') }}</v-card-title>
        <v-card-text><DatasetImportSourcePanel v-if="originOpen && originVersionId" :project-id="projectId" :dataset-id="dataset.id" :version-id="originVersionId" history /></v-card-text>
        <v-card-actions><v-spacer /><v-btn variant="text" @click="originOpen=false">{{ t('training_core.common.actions.close', '关闭') }}</v-btn></v-card-actions>
      </v-card>
    </v-dialog>

  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { loadDatasetVersions } from '../composables/loadDatasetVersions.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import DatasetImportSourcePanel from './DatasetImportSourcePanel.vue'
import { formatSize, formatTime } from '../composables/useFormatting.ts'
import { sameUuid } from '../utils/uuid.ts'

interface DatasetVersionsDataset {
  id: string
  project_id?: string
  name?: string
}

interface DatasetVersionItem {
  id: string
  dataset_id?: string
  project_id?: string
  version: string
  branch_id?: string
  total_size_bytes?: number
  file_count?: number
  sample_count?: number | null
  source_uri?: string
  content_hash?: string
  created_by_name?: string
  created_at?: string | null
}

interface DatasetBranchItem {
  id: string
  name: string
  is_locked?: boolean
}

interface DatasetTagItem {
  id: string
  version_id: string
  name: string
}

interface ListResponse<TItem> {
  list?: TItem[]
}

function externalImportReference(value?: string) {
  const scheme = /^([a-z][a-z0-9+.-]*):\/\//i.exec(value || '')?.[1]?.toLowerCase()
  return Boolean(scheme && !['s3-object', 'git-bundle', 'file', 'http', 'https'].includes(scheme))
}

const props = defineProps<{
  dataset: DatasetVersionsDataset
  projectId: string
  highlightVersionId?: string
}>()

function isHighlightedVersion(versionId: string): boolean {
  return sameUuid(String(props.highlightVersionId || '').trim(), String(versionId || '').trim())
}
const emit = defineEmits<{ (event: 'loaded', versions: DatasetVersionItem[]): void }>()

const { apiCall, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()
const router = useRouter()
const originOpen = ref(false)
const originVersionId = ref('')

const emptyText = t('training_core.common.empty', '-')
const versions = ref<DatasetVersionItem[]>([])
const branches = ref<DatasetBranchItem[]>([])
const tags = ref<DatasetTagItem[]>([])
const loading = ref(false)
const loadError = ref('')
let loadSerial = 0

async function load(): Promise<void> {
  const serial = ++loadSerial
  loadError.value = ''
  if (!props.dataset?.id || !props.projectId) return
  loading.value = true
  try {
    const [verResp, brResp, tagResp] = await Promise.all([
      loadDatasetVersions(apiCall, props.projectId, props.dataset.id, () => serial === loadSerial),
      apiCall<ListResponse<DatasetBranchItem>>(c => c.get<ListResponse<DatasetBranchItem>>(trainingEndpoints.datasets.branches(String(props.dataset.id))), { silent: true }),
      apiCall<ListResponse<DatasetTagItem>>(c => c.get<ListResponse<DatasetTagItem>>(trainingEndpoints.datasets.tags(String(props.dataset.id))), { silent: true }),
    ])
    if (serial !== loadSerial) return
    if (!brResp || !Array.isArray(brResp.list) || !tagResp || !Array.isArray(tagResp.list)) throw new Error('Dataset version metadata unavailable')
    versions.value = verResp
    branches.value = brResp?.list ?? []
    tags.value = tagResp?.list ?? []
    emit('loaded', versions.value)
  } catch {
    if (serial !== loadSerial) return
    versions.value = []
    loadError.value = t('training_core.datasetVersions.errors.loadFailed')
  }
  finally { if (serial === loadSerial) loading.value = false }
}

function getBranchName(branchId?: string): string {
  const branch = branches.value.find((item) => sameUuid(item.id, branchId || ''))
  return branch?.name || emptyText
}

function isBranchLocked(branchId?: string): boolean {
  const branch = branches.value.find((item) => sameUuid(item.id, branchId || ''))
  return !!branch?.is_locked
}

function getVersionTags(versionId: string): DatasetTagItem[] {
  return tags.value.filter((item) => sameUuid(item.version_id, versionId))
}

function browseVersion(version: DatasetVersionItem): void {
  router.push({
    path: `/plugins/training-core/datasets/${props.dataset.id}/resources`,
    query: { projectId: props.projectId, versionId: version.id },
  })
}

function diffVersion(version: DatasetVersionItem): void {
  if (versions.value.length < 2) return
  router.push({
    path: `/plugins/training-core/datasets/${props.dataset.id}/compare`,
    query: { projectId: props.projectId, versionId: version.id },
  })
}

function shortHash(h: string | null | undefined): string {
  if (!h) return emptyText
  return String(h).slice(0, 12) + '…'
}

function copyHash(hash: string | null | undefined): void {
  if (!hash) return
  navigator.clipboard.writeText(hash).then(() => {
    showSuccess(t('training_core.datasetVersions.messages.hashCopied', '已复制 Hash 到剪贴板'))
  }).catch(() => {
    const el = document.createElement('textarea')
    el.value = hash
    document.body.appendChild(el)
    el.select()
    document.execCommand('copy')
    document.body.removeChild(el)
    showSuccess(t('training_core.datasetVersions.messages.hashCopied', '已复制 Hash 到剪贴板'))
  })
}

watch(() => [props.projectId, props.dataset?.id], () => {
  versions.value = []
  branches.value = []
  tags.value = []
  loading.value = false
  void load()
}, { immediate: true })
onBeforeUnmount(() => { ++loadSerial })
</script>

<style scoped>
.dataset-versions-container {
  min-width: 0;
}

.dataset-versions {
  min-width: 0;
}

.dataset-versions__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 13px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.dataset-versions__title-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.dataset-versions__title {
  margin: 0;
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-versions__pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.74);
}

.dataset-versions__body {
  padding: 20px;
}

.dataset-versions__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 40px 20px;
  border: 1px dashed rgba(var(--v-border-color), 0.22);
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.1);
  text-align: center;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.66);
}

.dataset-versions__empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
}

.dataset-versions__empty-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
}

.versions-table {
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
}

.versions-table :deep(tr:hover) {
  background-color: rgba(var(--v-theme-primary), 0.04) !important;
}

.versions-table :deep(th) {
  height: 40px !important;
  font-size: 11.5px !important;
  font-weight: 600 !important;
  color: rgba(var(--v-theme-on-surface), 0.65) !important;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85)) !important;
  background-color: rgba(var(--v-theme-surface-variant), 0.12) !important;
}

.versions-table :deep(td) {
  height: 52px !important;
  font-variant-numeric: tabular-nums;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.6)) !important;
}

.versions-table :deep(th:first-child),
.versions-table :deep(td:first-child) {
  padding-left: 20px !important;
}

.versions-table :deep(th:last-child),
.versions-table :deep(td:last-child) {
  padding-right: 20px !important;
}

@media (max-width: 599px) {
  .dataset-versions__header {
    padding: 12px 16px;
  }

  .dataset-versions__body {
    padding: 16px;
  }

  .versions-table :deep(th:first-child),
  .versions-table :deep(td:first-child) {
    padding-left: 16px !important;
  }

  .versions-table :deep(th:last-child),
  .versions-table :deep(td:last-child) {
    padding-right: 16px !important;
  }
}

.version-chip {
  font-size: 11px !important;
  height: 22px !important;
  border-radius: 6px !important;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

.versions-table__row--highlighted {
  background: rgba(var(--v-theme-primary), 0.08) !important;
}

.hash-container {
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.hash-code {
  background: rgba(var(--v-theme-background), 0.65);
  color: rgb(var(--v-theme-on-surface));
  padding: 2px 8px;
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px !important;
  letter-spacing: 0.4px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.hash-container:hover .hash-code {
  background: rgba(var(--v-theme-primary), 0.08);
  border-color: rgba(var(--v-theme-primary), 0.28);
}

.copy-hash-btn {
  opacity: 0.35;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.hash-container:hover .copy-hash-btn {
  opacity: 0.9;
}

.copy-hash-btn:hover {
  opacity: 1 !important;
  color: rgb(var(--v-theme-primary)) !important;
}
</style>
