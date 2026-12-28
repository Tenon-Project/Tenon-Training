<template>
  <v-container fluid class="dataset-resource-explorer">
    <div class="dataset-resource-explorer__crumbs text-caption text-medium-emphasis mb-2">
      <button type="button" class="crumb-link" @click="goToDatasets()">{{ t('training_core.datasetResourceExplorer.breadcrumb.datasets', '数据集') }}</button>
      <v-icon size="14">mdi-chevron-right</v-icon>
      <span>{{ dataset?.name || t('training_core.datasetResourceExplorer.datasetFallback', '数据集') }}</span>
      <v-icon size="14">mdi-chevron-right</v-icon>
      <span>{{ selectedVersionLabel || t('training_core.datasetResourceExplorer.title', '文件查看器') }}</span>
    </div>

    <v-card variant="outlined" class="dataset-resource-explorer__header mb-3">
      <div class="d-flex align-center flex-wrap ga-3">
        <div class="dataset-resource-explorer__title-wrap">
          <div class="d-flex align-center ga-2"><v-icon color="primary">mdi-database-search</v-icon><h1 class="text-h6 mb-0">{{ dataset?.name || t('training_core.datasetResourceExplorer.title', '数据集文件查看器') }}</h1></div>
          <div class="text-caption text-medium-emphasis mt-1">{{ fileCountLabel }}</div>
        </div>
        <v-spacer />
        <v-select v-model="selectedBranchId" :items="branchItems" item-title="title" item-value="id" :label="t('training_core.datasetResourceExplorer.fields.branch', '分支')" density="compact" variant="outlined" hide-details class="resource-select" @update:model-value="onBranchChange" />
        <v-select v-model="versionSelection" :items="versionItems" item-title="title" item-value="id" :label="t('training_core.datasetResourceExplorer.fields.version', '版本')" density="compact" variant="outlined" hide-details class="resource-select" @update:model-value="onVersionChange" />
        <v-btn icon="mdi-refresh" variant="text" size="small" class="resource-refresh-button" :loading="filesLoading" :aria-label="t('training_core.datasetResourceExplorer.actions.refresh', '刷新')" :title="t('training_core.datasetResourceExplorer.actions.refresh', '刷新')" @click="loadFiles" />
        <v-btn class="resource-action-button--desktop" variant="tonal" prepend-icon="mdi-download" :disabled="!canAccessFile" @click="viewerRef?.doDownload()">{{ t('training_core.datasetResourceExplorer.actions.download', '下载') }}</v-btn>
        <v-btn class="resource-action-button--desktop" variant="tonal" prepend-icon="mdi-open-in-new" :disabled="!canAccessFile" @click="viewerRef?.openInNewWindow()">{{ t('training_core.datasetResourceExplorer.actions.openWindow', '在新窗口查看') }}</v-btn>
        <v-btn class="resource-action-button--desktop" variant="tonal" prepend-icon="mdi-content-copy" :loading="copyingPath" :disabled="!selectedFile" @click="copySelectedPath">{{ t('training_core.datasetResourceExplorer.actions.copyPath', '复制路径') }}</v-btn>
        <v-btn variant="text" prepend-icon="mdi-arrow-left" @click="backToDatasetDetail()">{{ t('training_core.datasetResourceExplorer.actions.backToDetail', '返回数据集详情') }}</v-btn>
      </div>
    </v-card>

    <v-alert v-if="loadError" type="warning" variant="tonal" density="compact" class="mb-3">{{ loadError }}</v-alert>
    <v-alert v-if="versionCatalogError" type="error" variant="tonal" density="compact" class="mb-3">
      {{ versionCatalogError }}
      <template #append><v-btn variant="text" size="small" :loading="versionsLoading" @click="retryVersions">{{ t('training_core.common.actions.retry') }}</v-btn></template>
    </v-alert>

    <div class="dataset-resource-explorer__workspace">
      <v-card variant="outlined" class="resource-panel resource-panel--tree">
        <div class="resource-panel__heading"><span>{{ t('training_core.datasetResourceExplorer.sections.tree', '目录') }}</span><v-btn icon="mdi-refresh" size="small" variant="text" :loading="filesLoading" :aria-label="t('training_core.datasetResourceExplorer.actions.refresh', '刷新')" :title="t('training_core.datasetResourceExplorer.actions.refresh', '刷新')" @click="loadFiles" /></div>
        <DatasetFileTree ref="fileTreeRef" :search="fileSearch || ''" :project-id="projectId" :dataset-id="datasetId" :version-id="selectedVersionId" :initial-prefix="prefix" :initial-path="selectedFile?.path" @select-file="selectFile" @prefix-change="onTreePrefixChange" @files-change="onFilesChange" @load-error="onFileIndexError" />
      </v-card>

      <v-card variant="outlined" class="resource-panel resource-panel--list">
        <div class="resource-panel__heading">
          <div class="resource-panel__path">
            <button type="button" class="crumb-link" @click="openPrefix('')">{{ t('training_core.datasetResourceExplorer.sections.files', '文件') }}</button>
            <template v-if="prefix">
              <v-icon size="14">mdi-chevron-right</v-icon>
              <span class="resource-panel__path-text">{{ prefix }}</span>
            </template>
          </div>
          <span class="text-caption text-medium-emphasis">{{ fileCountLabel }}</span>
        </div>
        <div class="pa-3"><v-text-field v-model="fileSearch" density="compact" variant="outlined" hide-details prepend-inner-icon="mdi-magnify" :placeholder="t('training_core.datasetResourceExplorer.search', '搜索当前版本文件')" clearable /></div>
        <div v-if="visibleFiles.length || prefix" class="resource-file-table" role="table" :aria-label="t('training_core.datasetResourceExplorer.table.ariaLabel', '当前目录文件')">
          <div class="resource-file-table__row resource-file-table__row--header" role="row">
            <span role="columnheader">{{ t('training_core.datasetResourceExplorer.table.name', '名称') }}</span>
            <span role="columnheader">{{ t('training_core.datasetResourceExplorer.table.type', '类型') }}</span>
            <span role="columnheader">{{ t('training_core.datasetResourceExplorer.table.size', '大小') }}</span>
            <span role="columnheader">{{ t('training_core.datasetResourceExplorer.table.indexedAt', '索引时间') }}</span>
          </div>
          <button
            v-if="prefix"
            type="button"
            class="resource-file-table__row resource-file-table__row--item resource-file-table__row--parent"
            role="row"
            :aria-label="t('training_core.datasetResourceExplorer.actions.parentDirectory', '上级目录')"
            @click="openPrefix(parentPrefix)"
          >
            <span class="resource-file-table__name" role="cell">
              <v-icon size="18">mdi-arrow-up-left</v-icon>
              <span class="resource-file-table__name-text">{{ t('training_core.datasetResourceExplorer.actions.parentDirectoryShort', '..') }}</span>
            </span>
            <span role="cell"><small>{{ t('training_core.datasetResourceExplorer.table.type', '类型') }}</small>{{ t('training_core.datasetResourceExplorer.actions.parentDirectory', '上级目录') }}</span>
            <span role="cell"><small>{{ t('training_core.datasetResourceExplorer.table.size', '大小') }}</small>{{ t('training_core.common.empty', '-') }}</span>
            <span role="cell"><small>{{ t('training_core.datasetResourceExplorer.table.indexedAt', '索引时间') }}</small>{{ t('training_core.common.empty', '-') }}</span>
          </button>
          <button
            v-for="item in visibleFiles"
            :key="item.path"
            type="button"
            class="resource-file-table__row resource-file-table__row--item"
            :class="{ 'resource-file-table__row--selected': selectedFile?.path === item.path }"
            role="row"
            :aria-current="selectedFile?.path === item.path ? 'true' : undefined"
            @click="item.type === 'dir' ? openPrefix(item.path) : selectFile(item)"
          >
            <span class="resource-file-table__name" role="cell">
              <v-icon size="18" :color="item.type === 'dir' ? 'primary' : undefined" :icon="item.type === 'dir' ? 'mdi-folder-outline' : fileIcon(item)" />
              <span class="resource-file-table__name-text">{{ fileName(item.path) }}</span>
            </span>
            <span role="cell"><small>{{ t('training_core.datasetResourceExplorer.table.type', '类型') }}</small>{{ item.type === 'dir' ? t('training_core.datasetResourceExplorer.folder', '文件夹') : item.mime_type || t('training_core.datasetResourceExplorer.metadata.binary', '二进制文件') }}</span>
            <span role="cell"><small>{{ t('training_core.datasetResourceExplorer.table.size', '大小') }}</small>{{ item.type === 'dir' ? t('training_core.common.empty', '-') : formatSize(item.size_bytes) }}</span>
            <span role="cell"><small>{{ t('training_core.datasetResourceExplorer.table.indexedAt', '索引时间') }}</small>{{ item.type === 'dir' ? t('training_core.common.empty', '-') : formatTime(item.created_at) }}</span>
          </button>
        </div>
        <div v-else-if="!loadError" class="resource-empty"><v-icon size="42" class="mb-2">mdi-file-search-outline</v-icon><div>{{ filesLoading ? t('training_core.datasetResourceExplorer.loading', '正在加载文件...') : t('training_core.datasetResourceExplorer.empty.files', '当前版本暂无可浏览文件') }}</div></div>
        <v-btn v-if="files.length < folderTotal" block variant="text" @click="fileTreeRef?.loadMore()">{{ t('training_core.datasetFileTree.more', '加载更多') }}</v-btn>
      </v-card>

    </div>

    <v-navigation-drawer
      v-if="!isNarrowPhone"
      v-model="desktopPreviewOpen"
      location="right"
      temporary
      disable-route-watcher
      width="560"
      class="resource-preview-drawer"
      :aria-label="t('training_core.datasetResourceExplorer.actions.desktopPreview', '文件详情')"
    >
      <div class="resource-preview-drawer__header">
        <span>{{ t('training_core.datasetResourceExplorer.actions.desktopPreview', '文件详情') }}</span>
        <v-btn
          icon="mdi-close"
          variant="text"
          size="small"
          :aria-label="t('training_core.datasetResourceExplorer.actions.closePreview', '关闭文件详情')"
          :title="t('training_core.datasetResourceExplorer.actions.closePreview', '关闭文件详情')"
          @click="desktopPreviewOpen = false"
        />
      </div>
      <div v-if="selectedFile" class="resource-preview-actions">
        <v-btn color="primary" variant="flat" prepend-icon="mdi-download" :disabled="!canAccessFile" @click="viewerRef?.doDownload()">
          {{ t('training_core.datasetResourceExplorer.actions.download', '下载') }}
        </v-btn>
        <v-btn variant="outlined" prepend-icon="mdi-open-in-new" :disabled="!canAccessFile" @click="viewerRef?.openInNewWindow()">
          {{ t('training_core.datasetResourceExplorer.actions.openWindow', '在新窗口查看') }}
        </v-btn>
        <v-btn variant="outlined" prepend-icon="mdi-content-copy" :loading="copyingPath" @click="copySelectedPath">
          {{ t('training_core.datasetResourceExplorer.actions.copyPath', '复制路径') }}
        </v-btn>
      </div>
      <DatasetResourcePreviewPanel
        ref="viewerRef"
        :file="selectedFile"
        :project-id="projectId"
        :dataset-id="datasetId"
        :version-id="selectedVersionId"
        :show-heading="false"
      />
    </v-navigation-drawer>

    <v-bottom-sheet
      v-if="isNarrowPhone"
      v-model="mobilePreviewOpen"
      location="bottom"
      class="resource-preview-sheet sm-bottom-sheet"
      :aria-label="t('training_core.datasetResourceExplorer.actions.mobilePreview', '文件详情')"
    >
      <div class="resource-preview-sheet__card sm-bottom-sheet__surface">
        <div class="resource-preview-sheet__header sm-detail-panel__header">
          <PluginSheetHandle :label="t('training_core.sheet.close', '向下拖动或点击关闭')" @close="mobilePreviewOpen = false" />
          <span>{{ t('training_core.datasetResourceExplorer.actions.mobilePreview', '文件详情') }}</span>
          <div class="sm-detail-panel__tools"><v-btn icon="mdi-close" variant="text" size="small" :aria-label="t('training_core.datasetResourceExplorer.actions.closePreview', '关闭文件详情')" :title="t('training_core.datasetResourceExplorer.actions.closePreview', '关闭文件详情')" @click="mobilePreviewOpen = false" /></div>
        </div>
        <div class="sm-detail-panel__body">
        <div v-if="selectedFile" class="resource-preview-actions resource-preview-sheet__actions">
          <v-btn color="primary" variant="flat" prepend-icon="mdi-download" :disabled="!canAccessFile" @click="viewerRef?.doDownload()">
            {{ t('training_core.datasetResourceExplorer.actions.download', '下载') }}
          </v-btn>
          <v-btn variant="outlined" prepend-icon="mdi-open-in-new" :disabled="!canAccessFile" @click="viewerRef?.openInNewWindow()">
            {{ t('training_core.datasetResourceExplorer.actions.openWindow', '在新窗口查看') }}
          </v-btn>
          <v-btn variant="outlined" prepend-icon="mdi-content-copy" :loading="copyingPath" @click="copySelectedPath">
            {{ t('training_core.datasetResourceExplorer.actions.copyPath', '复制路径') }}
          </v-btn>
        </div>
        <DatasetResourcePreviewPanel ref="viewerRef" :file="selectedFile" :project-id="projectId" :dataset-id="datasetId" :version-id="selectedVersionId" :show-heading="false" />
        </div>
      </div>
    </v-bottom-sheet>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { PluginSheetHandle } from '@tenon/plugin-ui'
import { useDisplay } from 'vuetify'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { parseExactDatasetFile } from './utils/datasetFileList.ts'
import { loadDatasetVersions } from './composables/loadDatasetVersions.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatSize, formatTime } from './composables/useFormatting.ts'
import DatasetFileTree from './components/DatasetFileTree.vue'
import DatasetResourcePreviewPanel from './components/DatasetResourcePreviewPanel.vue'
import { trainingRouteParam } from './utils/routeParams.ts'
import { sameUuid as sameId } from './utils/uuid.ts'

interface DatasetBranchSummary { id: string; name: string; head_version_id?: string | null }
interface DatasetDetailItem { id: string; project_id: string; name: string; default_branch?: DatasetBranchSummary | null }
interface DatasetVersionItem { id: string; version?: string; name?: string; branch_id?: string }
interface FileItem { path: string; type: 'file' | 'dir'; size_bytes: number; blob_hash: string; mime_type: string; created_at?: string | null; is_symlink: boolean; link_target: string }
interface ListResponse<T> { list?: T[] }
interface ViewerExpose { canAccessFile: boolean; doDownload: () => void; openInNewWindow: () => void; copyPath: () => Promise<void> }
interface FileTreeExpose { refresh: () => void; loadMore: () => void }

const route = useRoute()
const router = useRouter()
const { apiCall, showSuccess, showError } = useTrainingApi()
const copyingPath = ref(false)
let copyDisposed = false
const { t } = useTrainingI18n()
const { width } = useDisplay()
const dataset = ref<DatasetDetailItem | null>(null)
const branches = ref<DatasetBranchSummary[]>([])
const versions = ref<DatasetVersionItem[]>([])
const selectedBranchId = ref(String(route.query.branchId || ''))
const selectedVersionId = ref(String(route.query.versionId || ''))
const selectedFile = ref<FileItem | null>(null)
const files = ref<FileItem[]>([])
const prefix = ref(String(route.query.path || '').replace(/[^/]+$/, ''))
const fileSearch = ref('')
const filesLoading = ref(false)
const loadError = ref('')
const versionCatalogError = ref('')
const versionsLoading = ref(false)
let versionCatalogSerial = 0
let targetSerial = 0
const viewerRef = ref<ViewerExpose | null>(null)
const canAccessFile = computed(() => Boolean(selectedFile.value && viewerRef.value?.canAccessFile))
const fileTreeRef = ref<FileTreeExpose | null>(null)
const desktopPreviewOpen = ref(false)
const mobilePreviewOpen = ref(false)
const datasetId = computed(() => trainingRouteParam(route, 'datasetId'))
const projectId = computed(() => String(dataset.value?.project_id || route.query.projectId || ''))
const datasetDetailRoute = computed(() => ({ path: `/plugins/training-core/datasets/${datasetId.value}`, query: projectId.value ? { projectId: projectId.value } : undefined }))
const { goBack: goBackToDetail, hasValidEntryBack, getEntryBackPathname } = useTrainingPageBack({
  fallback: () => datasetDetailRoute.value,
})

function goToDatasets(): void {
  const target = projectId.value
    ? `/plugins/training-core/projects/${projectId.value}/datasets`
    : '/plugins/training-core/projects'
  void router.push(target)
}

function backToDatasetDetail(): void {
  const detailPath = `/plugins/training-core/datasets/${datasetId.value}`
  if (datasetId.value && getEntryBackPathname() === detailPath && hasValidEntryBack()) {
    void goBackToDetail()
    return
  }
  void router.push(datasetDetailRoute.value)
}
const branchItems = computed(() => branches.value.map(branch => ({ id: branch.id, title: branch.name })))
const defaultBranchId = computed(() => String(
  dataset.value?.default_branch?.id
    || branches.value.find(branch => branch.name === 'main')?.id
    || '',
))
// Web 直传版本不绑定分支（branch_id 为空），归入默认分支展示，
// 否则资源页版本下拉对 Web 上传数据集永远为空（E47）。
const scopedVersions = computed(() => selectedBranchId.value
  ? versions.value.filter(version => version.branch_id
    ? sameId(String(version.branch_id), selectedBranchId.value)
    : sameId(selectedBranchId.value, defaultBranchId.value))
  : versions.value)
const versionItems = computed(() => scopedVersions.value.map(v => ({
  id: String(v.id),
  title: String(v.version || v.name || t('training_core.datasetResourceExplorer.unnamedVersion', '未命名版本')),
})))
const selectedVersionLabel = computed(() => versionItems.value.find(v => v.id === selectedVersionId.value)?.title || '')
const versionSelection = computed({
  get: () => versionItems.value.some(version => sameId(version.id, selectedVersionId.value)) ? selectedVersionId.value : '',
  set: (value: unknown) => { selectedVersionId.value = typeof value === 'string' ? value : '' },
})
const isNarrowPhone = ref(false)
let narrowPhoneMediaQuery: MediaQueryList | null = null
function updateResponsiveMode(): void {
  const cssViewportWidth = typeof document !== 'undefined' ? document.documentElement.clientWidth : 0
  isNarrowPhone.value = width.value <= 700 || cssViewportWidth <= 700 || Boolean(narrowPhoneMediaQuery?.matches)
}
const currentFolderEntries = computed(() => {
  const entries = new Map<string, FileItem>()
  const trimmedPrefix = prefix.value.replace(/^\/+/, '').replace(/\/+$/, '')
  const currentPrefix = trimmedPrefix ? `${trimmedPrefix}/` : ''

  for (const item of files.value) {
    const normalizedPath = item.path.replace(/^\/+/, '')
    if (currentPrefix && !normalizedPath.startsWith(currentPrefix)) continue
    const relativePath = (currentPrefix ? normalizedPath.slice(currentPrefix.length) : normalizedPath).replace(/^\/+|\/+$/g, '')
    if (!relativePath) continue
    const parts = relativePath.split('/')
    if (parts.length === 1) {
      const entryPath = item.type === 'dir' && !normalizedPath.endsWith('/') ? `${normalizedPath}/` : normalizedPath
      entries.set(entryPath, item.type === 'dir' ? { ...item, path: entryPath } : item)
      continue
    }
    const directoryPath = `${currentPrefix}${parts[0]}/`
    if (!entries.has(directoryPath)) {
      entries.set(directoryPath, {
        path: directoryPath,
        type: 'dir',
        size_bytes: 0,
        blob_hash: '',
        mime_type: '',
        is_symlink: false,
        link_target: '',
      })
    }
  }

  return [...entries.values()].sort((left, right) => {
    if (left.type !== right.type) return left.type === 'dir' ? -1 : 1
    return left.path.localeCompare(right.path)
  })
})
const folderTotal = ref(0)
const fileCountLabel = computed(() => loadError.value ? t('training_core.common.empty') : t(
  'training_core.datasetResourceExplorer.entryCount',
  '共 {count} 项',
  { count: folderTotal.value },
))
const visibleFiles = computed(() => {
  const q = (fileSearch.value || '').trim().toLowerCase()
  return currentFolderEntries.value
    .filter(item => !q || item.path.toLowerCase().includes(q))
})
const parentPrefix = computed(() => {
  const normalized = prefix.value.replace(/\/+$/, '')
  const separator = normalized.lastIndexOf('/')
  return separator >= 0 ? normalized.slice(0, separator + 1) : ''
})

function findBranch(branchId: string): DatasetBranchSummary | undefined {
  return branches.value.find(branch => sameId(branch.id, branchId))
}

function findVersion(versionId: string): DatasetVersionItem | undefined {
  return versions.value.find(version => sameId(version.id, versionId))
}

async function loadDataset(): Promise<void> {
  dataset.value = await apiCall<DatasetDetailItem>(
    c => c.get(trainingEndpoints.datasets.detail(datasetId.value)),
    { silent: true },
  )
}

async function loadBranches(): Promise<void> {
  const response = await apiCall<ListResponse<DatasetBranchSummary>>(
    client => client.get<ListResponse<DatasetBranchSummary>>(trainingEndpoints.datasets.branches(datasetId.value)),
    { silent: true },
  )
  branches.value = response?.list || []
  if (!findBranch(selectedBranchId.value)) {
    selectedBranchId.value = String(dataset.value?.default_branch?.id || branches.value[0]?.id || '')
  }
}

function selectVersionForCurrentBranch(preferredVersionId = ''): void {
  const preferredId = preferredVersionId || String(route.query.versionId || '')
  const branch = findBranch(selectedBranchId.value)
  const headVersionId = String(branch?.head_version_id || dataset.value?.default_branch?.head_version_id || '')
  const preferredVersion = findVersion(preferredId)
  const headVersion = findVersion(headVersionId)
  selectedVersionId.value = preferredVersion && scopedVersions.value.some(version => sameId(version.id, preferredVersion.id))
    ? String(preferredVersion.id)
    : headVersion && scopedVersions.value.some(version => sameId(version.id, headVersion.id))
      ? String(headVersion.id)
      : String(scopedVersions.value[0]?.id || '')
}

/**
 * 资源页允许通过 versionId 深链进入。版本是不可变事实，先据此恢复所属分支，
 * 再限定版本下拉选项，避免显示默认分支却加载另一分支的文件。
 */
function selectBranchForVersion(versionId: string): void {
  const branchId = String(
    findVersion(versionId)?.branch_id
      || branches.value.find(branch => sameId(String(branch.head_version_id || ''), versionId))?.id
      || '',
  )
  const branch = findBranch(branchId)
  if (branch) {
    selectedBranchId.value = String(branch.id)
  }
}

async function loadVersions(): Promise<void> {
  const serial = ++versionCatalogSerial
  versionCatalogError.value = ''
  if (!projectId.value) return
  versionsLoading.value = true
  try {
    const items = await loadDatasetVersions(apiCall, projectId.value, datasetId.value, () => serial === versionCatalogSerial)
    if (serial !== versionCatalogSerial) return
    versions.value = items
    const preferredVersionId = selectedVersionId.value || String(route.query.versionId || '')
    selectBranchForVersion(preferredVersionId)
    selectVersionForCurrentBranch(preferredVersionId)
  } catch {
    if (serial === versionCatalogSerial) versionCatalogError.value = t('training_core.datasetVersions.errors.loadFailed')
  } finally { if (serial === versionCatalogSerial) versionsLoading.value = false }
}
async function retryVersions(): Promise<void> { await loadVersions(); if (!versionCatalogError.value) loadFiles() }
function loadFiles(): void {
  fileTreeRef.value?.refresh()
}
function onFilesChange(items: FileItem[], total = items.length): void {
  folderTotal.value = total
  files.value = items
  const path = String(route.query.path || '')
  const found = files.value.find(file => file.type === 'file' && file.path === path)
  if (found) selectedFile.value = found
}
function onFileIndexError(message: string): void {
  loadError.value = message
  if (message) {
    selectedFile.value = null
    desktopPreviewOpen.value = false
    mobilePreviewOpen.value = false
  }
}
function selectFile(item: FileItem): void {
  if (item.type !== 'file') return
  ++targetSerial
  selectedFile.value = item
  if (isNarrowPhone.value) mobilePreviewOpen.value = true
  else desktopPreviewOpen.value = true
  syncQuery(item.path)
}
function openPrefix(path: string): void {
  ++targetSerial
  prefix.value = path.endsWith('/') ? path : `${path}/`
  selectedFile.value = null
  desktopPreviewOpen.value = false
  mobilePreviewOpen.value = false
  syncQuery(prefix.value)
}
function onTreePrefixChange(nextPrefix: string): void {
  if (nextPrefix === prefix.value) return
  ++targetSerial
  prefix.value = nextPrefix
  selectedFile.value = null
  desktopPreviewOpen.value = false
  mobilePreviewOpen.value = false
  syncQuery(prefix.value)
}
function syncQuery(path?: string): void {
  const query: Record<string, string> = {}
  if (projectId.value) query.projectId = projectId.value
  if (selectedBranchId.value) query.branchId = selectedBranchId.value
  if (selectedVersionId.value) query.versionId = selectedVersionId.value
  const resolvedPath = path === undefined ? String(route.query.path || '') : path
  if (resolvedPath) query.path = resolvedPath
  void router.replace({ query })
}
function onBranchChange(): void {
  selectedFile.value = null
  desktopPreviewOpen.value = false
  mobilePreviewOpen.value = false
  prefix.value = ''
  const branch = findBranch(selectedBranchId.value)
  selectVersionForCurrentBranch(String(branch?.head_version_id || ''))
  syncQuery('')
}
function onVersionChange(): void { selectedFile.value = null; desktopPreviewOpen.value = false; mobilePreviewOpen.value = false; prefix.value = ''; syncQuery('') }
async function copySelectedPath(): Promise<void> {
  const path = selectedFile.value?.path
  const version = selectedVersionId.value
  if (!path || copyingPath.value) return
  copyingPath.value = true
  const current = () => !copyDisposed && selectedFile.value?.path === path && selectedVersionId.value === version
  try {
    if (!viewerRef.value) throw new Error('File viewer unavailable')
    await viewerRef.value.copyPath()
    if (current()) showSuccess(t('training_core.datasetResourceExplorer.messages.pathCopied', '已复制文件路径'))
  } catch {
    if (current()) showError(t('training_core.datasetResourceExplorer.errors.copyFailed', '无法复制文件路径，请重试'))
  } finally { copyingPath.value = false }
}
function fileName(path: string): string { return path.split('/').pop() || path }
function fileIcon(item: FileItem): string { return item.mime_type?.startsWith('image/') ? 'mdi-file-image-outline' : 'mdi-file-outline' }
function prefixForFilePath(path: string): string {
  const normalized = path.replace(/^\/+/, '')
  const separator = normalized.lastIndexOf('/')
  return separator >= 0 ? normalized.slice(0, separator + 1) : ''
}
watch(() => [projectId.value, datasetId.value, selectedVersionId.value, route.query.path, scopedVersions.value], async () => {
  const value = String(route.query.path || '')
  const serial = ++targetSerial
  prefix.value = prefixForFilePath(value)
  const nextFile = files.value.find(file => file.path === value && file.type === 'file') || null
  selectedFile.value = nextFile
  if (!nextFile) {
    desktopPreviewOpen.value = false
    mobilePreviewOpen.value = false
  } else return
  if (!value || value.endsWith('/') || !projectId.value || !datasetId.value || !selectedVersionId.value
      || !scopedVersions.value.some(version => sameId(version.id, selectedVersionId.value))) return
  const identity = [projectId.value, datasetId.value, selectedVersionId.value]
  const current = () => serial === targetSerial && value === String(route.query.path || '')
    && identity.every((id, index) => id === [projectId.value, datasetId.value, selectedVersionId.value][index])
  try {
    const response = await apiCall<unknown>(c => c.get(trainingEndpoints.datasets.versionTree(identity[0], identity[1], identity[2]), {
      params: { path: value, recursive: true, page: 1, page_size: 1 },
    }), { silent: true })
    if (current()) selectedFile.value = parseExactDatasetFile(response, value)
  } catch {
    if (current()) selectedFile.value = null
  }
}, { immediate: true })
watch(selectedFile, file => {
  if (!file) return
  if (isNarrowPhone.value) mobilePreviewOpen.value = true
  else desktopPreviewOpen.value = true
})
watch(() => route.query.branchId, branchId => {
  const nextBranchId = String(branchId || '')
  const branch = findBranch(nextBranchId)
  if (branch && !sameId(nextBranchId, selectedBranchId.value)) {
    selectedBranchId.value = String(branch.id)
    selectedFile.value = null
    desktopPreviewOpen.value = false
    mobilePreviewOpen.value = false
    prefix.value = ''
    selectVersionForCurrentBranch(String(route.query.versionId || ''))
  }
})
watch(() => route.query.versionId, versionId => {
  const nextVersionId = String(versionId || '')
  if (!nextVersionId || sameId(nextVersionId, selectedVersionId.value)) return
  selectBranchForVersion(nextVersionId)
  const version = findVersion(nextVersionId)
  if (!version || !scopedVersions.value.some(candidate => sameId(candidate.id, version.id))) return
  selectedVersionId.value = String(version.id)
  selectedFile.value = null
  desktopPreviewOpen.value = false
  mobilePreviewOpen.value = false
  prefix.value = prefixForFilePath(String(route.query.path || ''))
})

onMounted(() => {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    narrowPhoneMediaQuery = window.matchMedia('(max-width: 700px)')
    narrowPhoneMediaQuery.addEventListener('change', updateResponsiveMode)
    window.addEventListener('resize', updateResponsiveMode)
  }
  updateResponsiveMode()
})
watch(width, updateResponsiveMode)
watch(isNarrowPhone, isMobile => {
  if (isMobile) {
    desktopPreviewOpen.value = false
    if (selectedFile.value) mobilePreviewOpen.value = true
  } else {
    mobilePreviewOpen.value = false
    if (selectedFile.value) desktopPreviewOpen.value = true
  }
})
onBeforeUnmount(() => {
  ++targetSerial
  copyDisposed = true
  ++versionCatalogSerial
  narrowPhoneMediaQuery?.removeEventListener('change', updateResponsiveMode)
  if (typeof window !== 'undefined') window.removeEventListener('resize', updateResponsiveMode)
})
onMounted(async () => {
  // 目录树拥有文件索引的读取和错误状态；元数据的局部失败不能覆盖已经成功的文件列表。
  try { await loadDataset() } catch { /* 保留路由参数作为只读浏览回退 */ }
  try { await loadBranches() } catch { /* 无分支时仍可按当前版本浏览 */ }
  await loadVersions()
})
</script>

<style scoped>
.dataset-resource-explorer {
  min-height: 0;
  margin: 0;
  padding: 0;
  background: transparent;
}

.dataset-resource-explorer .v-card {
  background: rgb(var(--v-theme-surface));
}

.dataset-resource-explorer__crumbs { display: flex; align-items: center; gap: 4px; }
.crumb-link { border: 0; background: transparent; color: rgb(var(--v-theme-primary)); cursor: pointer; padding: 0; }
.dataset-resource-explorer__header { padding: 16px 18px; }
.dataset-resource-explorer__title-wrap { min-width: 230px; }
.resource-select { width: 220px; }
.resource-refresh-button { flex: 0 0 auto !important; }
.dataset-resource-explorer__workspace { display: grid; grid-template-columns: minmax(220px, .9fr) minmax(320px, 1.4fr); gap: 12px; align-items: stretch; }
.resource-panel { min-width: 0; min-height: 560px; overflow: hidden; }
.resource-panel--tree :deep(.dataset-file-tree__list) { max-height: 470px; overflow-y: auto; }
.resource-empty { display: flex; min-height: 240px; padding: 24px; flex-direction: column; align-items: center; justify-content: center; text-align: center; color: rgba(var(--v-theme-on-surface), .62); }
.resource-panel__heading { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; font-size: 13px; font-weight: 600; border-bottom: 1px solid rgba(var(--v-border-color), .12); }
.resource-file-table { max-height: 470px; overflow: auto; }
.resource-file-table__row { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr) minmax(0, .65fr) minmax(0, 1.1fr); gap: 8px; align-items: center; width: 100%; min-width: 0; min-height: 48px; padding: 8px 10px; border: 0; border-bottom: 1px solid rgba(var(--v-border-color), .10); color: rgb(var(--v-theme-on-surface)); text-align: left; }
.resource-file-table__row--header { min-height: 38px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; font-weight: 600; position: sticky; top: 0; z-index: 1; background: rgb(var(--v-theme-surface)); }
.resource-file-table__row--item { cursor: pointer; background: transparent; font: inherit; }
.resource-file-table__row--item:hover, .resource-file-table__row--selected { background: rgba(var(--v-theme-primary), .08); }
.resource-file-table__row--parent { color: rgb(var(--v-theme-primary)); }
.resource-file-table__row span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.resource-file-table__name { display: flex; align-items: center; gap: 6px; }
.resource-file-table__name-text { overflow: hidden; text-overflow: ellipsis; }
.resource-file-table__row small { display: none; }
.resource-preview-drawer { background: rgb(var(--v-theme-surface)); }
.resource-preview-drawer :deep(.v-navigation-drawer__content) { background: rgb(var(--v-theme-surface)); }
.resource-preview-drawer__header { display: flex; align-items: center; justify-content: space-between; min-height: 56px; padding: 8px 14px 8px 18px; border-bottom: 1px solid rgba(var(--v-border-color), .12); color: rgb(var(--v-theme-on-surface)); font-weight: 600; }
.resource-preview-sheet__header { font-weight: 600; align-items: center; }
.resource-preview-actions { display: flex; flex-wrap: wrap; gap: 8px; padding: 10px 14px; border-bottom: 1px solid rgba(var(--v-border-color), .12); background: rgb(var(--v-theme-surface)); }
.resource-preview-actions .v-btn { flex: 1 1 140px; min-width: 0; }
.resource-action-button--desktop { display: inline-flex; }
.dataset-resource-explorer__header, .resource-panel { border-radius: 10px; }
.resource-panel__path { display: flex; align-items: center; gap: 4px; min-width: 0; overflow: hidden; }
.resource-panel__path-text { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12.5px; color: rgb(var(--v-theme-on-surface)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.resource-file-table__row--item:hover { background: rgba(var(--v-theme-primary), 0.045); }
.resource-file-table__row--selected { background: rgba(var(--v-theme-primary), 0.08) !important; box-shadow: inset 3px 0 0 rgb(var(--v-theme-primary)); }

@media (max-width: 1100px) {
  .dataset-resource-explorer__workspace { grid-template-columns: minmax(180px, .72fr) minmax(300px, 1.2fr); gap: 8px; }
  .resource-panel { min-height: 600px; }
}

@media (max-width: 820px) and (min-width: 701px) {
  .dataset-resource-explorer__workspace { grid-template-columns: minmax(190px, .78fr) minmax(280px, 1.22fr); }
}

@media (max-width: 700px) {
  .dataset-resource-explorer__workspace { grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .resource-panel--tree { display: none; }
  .resource-panel { min-height: 520px; }
  .resource-select { width: 100%; }
  .dataset-resource-explorer__header .v-btn { flex: 1 1 auto; }
  .resource-action-button--desktop { display: none; }
  .resource-file-table { max-height: none; }
  .resource-file-table__row { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 12px; padding: 10px 12px; }
  .resource-file-table__row--header { display: none; }
  .resource-file-table__row--item > span:not(.resource-file-table__name) { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-width: 0; font-size: 12px; }
  .resource-file-table__row--item > span:not(.resource-file-table__name) small { display: inline; flex: 0 0 auto; color: rgba(var(--v-theme-on-surface), .58); }
  .resource-file-table__row--item > span:nth-child(2) { grid-column: 1 / -1; }
  .resource-file-table__row--item > span:nth-child(3), .resource-file-table__row--item > span:nth-child(4) { grid-row: 3; }
  .resource-file-table__row--parent > span:nth-child(2) { grid-column: 1 / -1; }
  .resource-file-table__row--parent > span:nth-child(3), .resource-file-table__row--parent > span:nth-child(4) { display: none; }
}

</style>
