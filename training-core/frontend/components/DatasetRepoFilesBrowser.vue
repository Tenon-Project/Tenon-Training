<template>
  <div class="repo-files">
    <div class="repo-files__toolbar">
      <div class="repo-files__refs">
        <slot name="branch-selector" />
        <v-select
          v-if="versionOptions.length"
          :model-value="activeVersionId"
          :items="versionOptions"
          item-title="title"
          item-value="value"
          :label="t('training_core.datasetDetail.fields.version', '版本')"
          variant="outlined"
          density="compact"
          hide-details
          class="repo-files__version-select"
          @update:model-value="onVersionSelect"
        />
      </div>

      <v-text-field
        v-model="fileFilter"
        :placeholder="t('training_core.datasetDetail.files.goToFile', '跳转到文件 / 按路径筛选...')"
        prepend-inner-icon="mdi-magnify"
        variant="outlined"
        density="compact"
        hide-details
        clearable
        class="repo-files__search"
      />

      <div class="repo-files__actions">
        <v-btn
          v-if="activeVersionId"
          size="small"
          variant="tonal"
          color="primary"
          prepend-icon="mdi-open-in-new"
          @click="emit('open-explorer', activeVersionId, selectedFile?.path || currentPrefix)"
        >{{ t('training_core.datasetDetail.files.openStandalone', '独立浏览器') }}</v-btn>
        <v-btn
          size="small"
          variant="text"
          icon="mdi-refresh"
          :loading="filesLoading"
          :title="t('training_core.common.actions.refresh', '刷新')"
          @click="emit('refresh-files')"
        />
      </div>
    </div>


    <v-alert v-if="filesError" type="error" variant="tonal" density="compact" class="mb-3">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ filesError }}</span>
        <v-btn size="small" variant="text" color="error" :loading="filesLoading" @click="emit('refresh-files')">
          {{ t('training_core.datasetDetail.errors.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>

    <div v-if="!activeVersionId" class="repo-files__empty-box">
      <div class="repo-files__empty-well">
        <span class="repo-files__empty-icon" aria-hidden="true">
          <v-icon size="22" color="primary">mdi-folder-outline</v-icon>
        </span>
        <p class="repo-files__empty-text">
          {{ t('training_core.datasetDetail.files.noVersion', '当前分支尚未包含版本，上传首个版本后即可在此浏览与预览数据文件。') }}
        </p>
        <v-btn v-if="canWrite" color="primary" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-upload" @click="emit('upload')">
          {{ t('training_core.datasetDetail.actions.uploadFirstVersion', '上传首个版本') }}
        </v-btn>
      </div>
    </div>

    <div v-else-if="!selectedFile" class="repo-files__box">
      <div v-if="activeVersion" class="repo-files__commit-bar">
        <div class="repo-files__commit-left">
          <div class="repo-files__avatar" aria-hidden="true">{{ creatorInitial }}</div>
          <span class="repo-files__author">{{ activeVersion.created_by_name || t('training_core.common.empty', '-') }}</span>
          <span class="repo-files__version-badge">{{ activeVersion.version }}</span>
          <button
            v-if="activeVersion.content_hash"
            type="button"
            class="repo-files__sha-pill"
            :title="t('training_core.datasetVersions.tooltips.copyHash', '复制完整 Hash')"
            @click="copyHash(activeVersion.content_hash)"
          >
            <code>{{ activeVersion.content_hash.slice(0, 7) }}</code>
            <v-icon size="12">{{ copiedHash ? 'mdi-check' : 'mdi-content-copy' }}</v-icon>
          </button>
        </div>
        <div class="repo-files__commit-right">
          <span class="repo-files__commit-time">{{ formatDateTime(activeVersion.created_at) }}</span>
          <button type="button" class="repo-files__commit-count" @click="emit('view-versions')">
            <v-icon size="14">mdi-history</v-icon>
            <span>{{ t('training_core.datasetDetail.files.commitCount', '{count} 个版本', { count: versionsCount }) }}</span>
          </button>
        </div>
      </div>

      <v-progress-linear v-if="filesLoading" indeterminate color="primary" height="2" />

      <div v-if="!filesLoading && visibleRows.length === 0" class="repo-files__empty-list">
        <v-icon size="32" color="medium-emphasis" class="mb-2">mdi-file-search-outline</v-icon>
        <div class="text-body-2 text-medium-emphasis">
          {{ normalizedFilter
            ? t('training_core.datasetDetail.files.noSearchMatch', '当前筛选条件下未找到匹配文件')
            : t('training_core.datasetDetail.overview.noFiles', '当前版本暂无文件索引') }}
        </div>
      </div>

      <div v-else class="repo-files__table">
        <div class="repo-files__row repo-files__row--head">
          <span>{{ t('training_core.datasetResourceExplorer.table.name', '名称') }}</span>
          <span>{{ t('training_core.datasetResourceExplorer.table.type', '类型') }}</span>
          <span class="text-end">{{ t('training_core.datasetResourceExplorer.table.size', '大小') }}</span>
          <span class="text-end">{{ t('training_core.datasetResourceExplorer.metadata.sha256', 'SHA-256') }}</span>
          <span class="text-end">{{ t('training_core.datasetResourceExplorer.table.indexedAt', '索引时间') }}</span>
        </div>

        <button
          v-if="currentPrefix && !normalizedFilter"
          type="button"
          class="repo-files__row repo-files__row--item"
          @click="openDirectory(parentPrefix)"
        >
          <span class="repo-files__cell-name">
            <v-icon size="18" color="primary">mdi-folder-arrow-up-outline</v-icon>
            <span>..</span>
          </span>
          <span class="repo-files__cell-muted">{{ t('training_core.datasetResourceExplorer.actions.parentDirectory', '上级目录') }}</span>
          <span></span>
          <span></span>
          <span></span>
        </button>

        <button
          v-for="entry in visibleRows"
          :key="entry.path"
          type="button"
          class="repo-files__row repo-files__row--item"
          @click="entry.type === 'dir' ? openDirectory(entry.path) : openFile(entry)"
        >
          <span class="repo-files__cell-name" :title="entry.path">
            <v-icon size="18" :color="iconFor(entry).color === 'default' ? undefined : iconFor(entry).color">
              {{ iconFor(entry).icon }}
            </v-icon>
            <span class="repo-files__entry-label">{{ entryDisplayName(entry) }}</span>
          </span>
          <span class="repo-files__cell-muted">
            <span class="repo-files__format-chip" :class="{ 'is-dir': entry.type === 'dir' }">
              {{ entry.type === 'dir' ? t('training_core.datasetResourceExplorer.folder', '文件夹') : iconFor(entry).formatLabel }}
            </span>
          </span>
          <span class="repo-files__cell-num">{{ entry.type === 'dir' ? '-' : formatSize(entry.size_bytes) }}</span>
          <span class="repo-files__cell-hash">{{ entry.blob_hash ? entry.blob_hash.slice(0, 8) : '-' }}</span>
          <span class="repo-files__cell-num">{{ entry.type === 'dir' ? '-' : formatDateTime(entry.created_at) }}</span>
        </button>
      </div>
    </div>

    <div v-else class="repo-files__blob-wrap">
      <div class="repo-files__blob-layout" :class="{ 'repo-files__blob-layout--with-tree': showSideTree }">
        <aside v-if="showSideTree" class="repo-files__side-tree">
          <DatasetFileTree
            :project-id="projectId"
            :dataset-id="datasetId"
            :version-id="activeVersionId"
            :initial-prefix="currentPrefix"
            :initial-path="selectedFile.path"
            @select-file="openFile"
            @prefix-change="onTreePrefixChange"
          />
        </aside>

        <div class="repo-files__blob-main">
          <div class="repo-files__blob-bar">
            <div class="repo-files__blob-bar-left">
              <v-btn
                size="small"
                variant="tonal"
                prepend-icon="mdi-arrow-left"
                @click="selectedFile = null"
              >{{ t('training_core.datasetDetail.files.backToFolder', '返回目录') }}</v-btn>
              <v-btn
                size="small"
                variant="text"
                :prepend-icon="showSideTree ? 'mdi-file-tree' : 'mdi-file-tree-outline'"
                @click="showSideTree = !showSideTree"
              >{{ t('training_core.datasetResourceExplorer.sections.tree', '目录树') }}</v-btn>
            </div>
            <div class="repo-files__blob-bar-actions">
              <v-btn
                size="small"
                variant="outlined"
                prepend-icon="mdi-content-copy"
                :loading="copyingPath"
                @click="copySelectedPath"
              >{{ t('training_core.datasetResourceExplorer.actions.copyPath', '复制路径') }}</v-btn>
              <v-btn
                size="small"
                variant="outlined"
                prepend-icon="mdi-open-in-new"
                :disabled="!canAccessFile"
                @click="viewerRef?.openInNewWindow()"
              >{{ t('training_core.datasetResourceExplorer.actions.openWindow', '在新窗口查看') }}</v-btn>
              <v-btn
                size="small"
                color="primary"
                variant="tonal"
                prepend-icon="mdi-download"
                :disabled="!canAccessFile"
                @click="viewerRef?.doDownload()"
              >{{ t('training_core.datasetResourceExplorer.actions.download', '下载') }}</v-btn>
            </div>
          </div>

          <DatasetFileViewer
            ref="viewerRef"
            :project-id="projectId"
            :dataset-id="datasetId"
            :version-id="activeVersionId"
            :file-path="selectedFile.path"
            :mime-type="selectedFile.mime_type"
            :blob-hash="selectedFile.blob_hash"
            :size-bytes="selectedFile.size_bytes"
          />

          <div class="repo-files__blob-meta">
            <div><small>{{ t('training_core.datasetResourceExplorer.metadata.path', '路径') }}</small><code>{{ selectedFile.path }}</code></div>
            <div><small>{{ t('training_core.datasetResourceExplorer.metadata.type', 'MIME') }}</small><span>{{ selectedFile.mime_type || 'application/octet-stream' }}</span></div>
            <div><small>{{ t('training_core.datasetResourceExplorer.metadata.size', '大小') }}</small><span>{{ formatSize(selectedFile.size_bytes) }}</span></div>
            <div><small>{{ t('training_core.datasetResourceExplorer.metadata.sha256', 'SHA-256') }}</small><code>{{ selectedFile.blob_hash || '-' }}</code></div>
          </div>
        </div>
      </div>
    </div>

    <div v-if="activeVersionId && !selectedFile && folderReadmeEntry && !normalizedFilter" class="mt-4">
      <div v-if="readmeLoading" class="repo-files__readme-loading">
        <v-progress-circular indeterminate size="18" width="2" color="primary" />
        <span>{{ t('training_core.datasetDetail.card.loadingReadme', '正在加载说明文档...') }}</span>
      </div>
      <DatasetCardMarkdown
        v-else-if="readmeContent !== null"
        :source="readmeContent"
        :title="folderReadmeEntry.path"
      >
        <template #actions>
          <v-btn size="x-small" variant="text" prepend-icon="mdi-file-eye-outline" @click="openFile(folderReadmeEntry)">
            {{ t('training_core.datasetDetail.card.openFile', '打开文件') }}
          </v-btn>
        </template>
      </DatasetCardMarkdown>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { fetchDatasetFileBlob } from '../composables/useDatasetFilePreview.ts'
import { formatDateTime, formatSize } from '../composables/useFormatting.ts'
import { findReadmeEntry, presentDatasetFile } from '../utils/datasetFileIcons.ts'
import DatasetCardMarkdown from './DatasetCardMarkdown.vue'
import DatasetFileTree from './DatasetFileTree.vue'
import DatasetFileViewer from './DatasetFileViewer.vue'

export interface RepoFileEntry {
  path: string
  type: 'file' | 'dir'
  size_bytes: number
  blob_hash?: string
  mime_type: string
  created_at?: string | null
  is_symlink?: boolean
  link_target?: string
}

export interface RepoVersionSummary {
  id: string
  version: string
  content_hash?: string
  created_by_name?: string
  created_at?: string | null
}

interface SelectOption {
  title: string
  value: string
}

interface ViewerExpose {
  canAccessFile: boolean
  doDownload: () => void
  openInNewWindow: () => void
  copyPath: () => Promise<void>
}

const props = withDefaults(defineProps<{
  projectId: string
  datasetId: string
  activeVersionId: string
  activeVersion: RepoVersionSummary | null
  versionOptions: SelectOption[]
  files: RepoFileEntry[]
  filesLoading?: boolean
  filesError?: string
  versionsCount?: number
  canWrite?: boolean
  initialPrefix?: string
  initialFilePath?: string
}>(), {
  filesLoading: false,
  filesError: '',
  versionsCount: 0,
  canWrite: false,
  initialPrefix: '',
  initialFilePath: '',
})

const emit = defineEmits<{
  'update:versionId': [value: string]
  'refresh-files': []
  'open-explorer': [versionId: string, path: string]
  upload: []
  'view-versions': []
}>()

const { httpClient, showSuccess, showError } = useTrainingApi()
const { t } = useTrainingI18n()

const currentPrefix = ref(props.initialPrefix || '')
const selectedFile = ref<RepoFileEntry | null>(null)
const fileFilter = ref('')
const showSideTree = ref(true)
const copiedHash = ref(false)
const copyingPath = ref(false)
const viewerRef = ref<ViewerExpose | null>(null)
const canAccessFile = computed(() => Boolean(selectedFile.value && viewerRef.value?.canAccessFile))

const readmeContent = ref<string | null>(null)
const readmeLoading = ref(false)
let readmeSerial = 0

const normalizedFilter = computed(() => (fileFilter.value ?? '').trim().toLowerCase())

const creatorInitial = computed(() => {
  const name = (props.activeVersion?.created_by_name || 'D').trim()
  return (name[0] || 'D').toUpperCase()
})

const parentPrefix = computed(() => {
  const clean = currentPrefix.value.replace(/\/+$/, '')
  const sep = clean.lastIndexOf('/')
  return sep >= 0 ? clean.slice(0, sep + 1) : ''
})

const currentDirectoryEntries = computed<RepoFileEntry[]>(() => {
  const map = new Map<string, RepoFileEntry>()
  const trimmedPrefix = currentPrefix.value.replace(/^\/+|\/+$/g, '')
  const scope = trimmedPrefix ? `${trimmedPrefix}/` : ''

  for (const item of props.files) {
    const normPath = item.path.replace(/^\/+/, '')
    if (scope && !normPath.startsWith(scope)) continue
    const rel = (scope ? normPath.slice(scope.length) : normPath).replace(/^\/+|\/+$/g, '')
    if (!rel) continue
    const parts = rel.split('/')
    if (parts.length === 1) {
      const entryPath = item.type === 'dir' && !normPath.endsWith('/') ? `${normPath}/` : normPath
      map.set(entryPath, item.type === 'dir' ? { ...item, path: entryPath } : item)
      continue
    }
    const dirPath = `${scope}${parts[0]}/`
    if (!map.has(dirPath)) {
      map.set(dirPath, {
        path: dirPath,
        type: 'dir',
        size_bytes: 0,
        mime_type: '',
      })
    }
  }

  return [...map.values()].sort((left, right) => {
    if (left.type !== right.type) return left.type === 'dir' ? -1 : 1
    return left.path.localeCompare(right.path)
  })
})

const visibleRows = computed<RepoFileEntry[]>(() => {
  const q = normalizedFilter.value
  if (!q) return currentDirectoryEntries.value
  return props.files
    .filter(item => item.path.toLowerCase().includes(q))
    .slice(0, 120)
})

const folderReadmeEntry = computed(() => findReadmeEntry(props.files, currentPrefix.value))

function fileBaseName(path: string): string {
  return path.replace(/\/+$/, '').split('/').pop() || path
}

function entryDisplayName(entry: RepoFileEntry): string {
  if (normalizedFilter.value) return entry.path
  return fileBaseName(entry.path)
}

function iconFor(entry: RepoFileEntry) {
  return presentDatasetFile(entry.path, entry.mime_type || '', entry.type === 'dir')
}

function openDirectory(prefix: string): void {
  currentPrefix.value = prefix
  selectedFile.value = null
}

/**
 * 处理侧边目录树的前缀变化。
 *
 * 目录树挂载与刷新时也会广播当前前缀，与已同步的前缀相同即非导航动作，
 * 此时必须保留已选文件，否则刚打开的查看器会被立即清空。
 */
function onTreePrefixChange(nextPrefix: string): void {
  if (nextPrefix === currentPrefix.value) return
  openDirectory(nextPrefix)
}

function openFile(entry: RepoFileEntry): void {
  if (entry.type === 'dir') {
    openDirectory(entry.path)
    return
  }
  const clean = entry.path.replace(/^\/+/, '')
  const sep = clean.lastIndexOf('/')
  currentPrefix.value = sep >= 0 ? clean.slice(0, sep + 1) : ''
  selectedFile.value = entry
}

function navigateToTarget(targetPath: string, isDir = false): void {
  if (!targetPath) {
    openDirectory('')
    return
  }
  if (isDir || targetPath.endsWith('/')) {
    const normalized = targetPath.endsWith('/') ? targetPath : `${targetPath}/`
    openDirectory(normalized)
    return
  }
  const matched = props.files.find(item => item.path === targetPath && item.type === 'file')
  if (matched) {
    openFile(matched)
  } else {
    const sep = targetPath.lastIndexOf('/')
    openDirectory(sep >= 0 ? targetPath.slice(0, sep + 1) : '')
  }
}

defineExpose({ navigateToTarget })

function onVersionSelect(val: unknown): void {
  if (typeof val === 'string' && val) {
    selectedFile.value = null
    currentPrefix.value = ''
    emit('update:versionId', val)
  }
}

async function copyHash(hash: string): Promise<void> {
  if (!hash || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(hash)
    copiedHash.value = true
    showSuccess(t('training_core.datasetVersions.messages.hashCopied', '已复制完整内容哈希'))
    setTimeout(() => { copiedHash.value = false }, 1800)
  } catch { /* ignore */ }
}

async function copySelectedPath(): Promise<void> {
  const filePath = selectedFile.value?.path
  if (!filePath || copyingPath.value) return
  copyingPath.value = true
  try {
    await navigator.clipboard?.writeText(filePath)
    showSuccess(t('training_core.datasetResourceExplorer.messages.pathCopied', '已复制文件路径'))
  } catch {
    showError(t('training_core.datasetResourceExplorer.errors.copyFailed', '无法复制文件路径，请重试'))
  } finally {
    copyingPath.value = false
  }
}

async function loadFolderReadme(): Promise<void> {
  const serial = ++readmeSerial
  const entry = folderReadmeEntry.value
  if (!entry || !props.activeVersionId || !props.projectId || !props.datasetId || !httpClient) {
    readmeContent.value = null
    readmeLoading.value = false
    return
  }
  readmeLoading.value = true
  try {
    const result = await fetchDatasetFileBlob(httpClient, props.projectId, props.datasetId, props.activeVersionId, entry.path)
    if (serial !== readmeSerial) return
    if (result) {
      readmeContent.value = new TextDecoder().decode(await result.blob.slice(0, 128 * 1024).arrayBuffer())
    } else {
      readmeContent.value = null
    }
  } catch {
    if (serial === readmeSerial) readmeContent.value = null
  } finally {
    if (serial === readmeSerial) readmeLoading.value = false
  }
}

watch(() => [props.activeVersionId, folderReadmeEntry.value?.path], () => {
  void loadFolderReadme()
}, { immediate: true })

watch(() => [props.initialPrefix, props.initialFilePath, props.files], () => {
  if (props.initialFilePath) {
    const match = props.files.find(item => item.path === props.initialFilePath && item.type === 'file')
    if (match) {
      openFile(match)
      return
    }
  }
  if (props.initialPrefix && !selectedFile.value) {
    currentPrefix.value = props.initialPrefix
  }
}, { immediate: true })
</script>

<style scoped>
.repo-files {
  min-width: 0;
}

.repo-files__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}

.repo-files__refs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.repo-files__version-select {
  width: 190px;
}

.repo-files__search {
  flex: 1 1 220px;
  min-width: 180px;
  max-width: 340px;
}

.repo-files__actions {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
}

.repo-files__empty-box {
  padding: 20px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
}

.repo-files__empty-well {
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
}

.repo-files__empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
}

.repo-files__empty-text {
  margin: 0;
  max-width: 480px;
  font-size: 13px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.repo-files__box {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.repo-files__commit-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding: 12px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
  font-size: 13px;
}

.repo-files__commit-left,
.repo-files__commit-right {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.repo-files__avatar {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: rgba(var(--v-theme-primary), 0.16);
  color: rgb(var(--v-theme-primary));
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.repo-files__author {
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.repo-files__sha-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border: 1px solid rgba(var(--v-border-color), 0.22);
  border-radius: 5px;
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-size: 11.5px;
  cursor: pointer;
}

.repo-files__sha-pill:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  color: rgb(var(--v-theme-primary));
}

.repo-files__commit-time {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.repo-files__commit-count {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  padding: 2px 6px;
  border-radius: 5px;
}

.repo-files__commit-count:hover {
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
}

.repo-files__empty-list {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 36px 20px;
}

.repo-files__table {
  display: flex;
  flex-direction: column;
}

.repo-files__row {
  display: grid;
  grid-template-columns: minmax(0, 2.2fr) minmax(84px, 0.8fr) minmax(72px, 0.7fr) minmax(88px, 0.7fr) minmax(136px, 1fr);
  gap: 10px;
  align-items: center;
  width: 100%;
  padding: 10px 20px;
  border: 0;
  background: transparent;
  text-align: left;
  font-size: 13px;
  color: rgb(var(--v-theme-on-surface));
}

.repo-files__row + .repo-files__row {
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.1));
}

.repo-files__row--head {
  padding-top: 8px;
  padding-bottom: 8px;
  font-size: 12px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.58);
  background: rgba(var(--v-theme-surface-variant), 0.08);
}

.repo-files__row--item {
  cursor: pointer;
}

.repo-files__row--item:hover {
  background: rgba(var(--v-theme-primary), 0.05);
}

.repo-files__cell-name {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
  font-weight: 500;
}

.repo-files__entry-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.repo-files__row--item:hover .repo-files__entry-label {
  color: rgb(var(--v-theme-primary));
}

.repo-files__cell-muted {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
}

.repo-files__cell-num,
.repo-files__cell-hash {
  text-align: right;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.64);
  font-variant-numeric: tabular-nums;
}

.repo-files__cell-hash {
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
}

.repo-files__format-chip,
.repo-files__version-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.repo-files__format-chip.is-dir,
.repo-files__version-badge {
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}

.repo-files__blob-wrap {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.repo-files__blob-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
}

.repo-files__blob-layout--with-tree {
  grid-template-columns: minmax(220px, 260px) minmax(0, 1fr);
}

.repo-files__side-tree {
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  min-width: 0;
}

.repo-files__side-tree :deep(.dataset-file-tree__list) {
  max-height: 600px;
  overflow-y: auto;
}

.repo-files__blob-main {
  min-width: 0;
}

.repo-files__blob-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
}

.repo-files__blob-bar-left,
.repo-files__blob-bar-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.repo-files__blob-meta {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  padding: 14px 20px;
  border-top: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  font-size: 12px;
}

.repo-files__blob-meta div {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.repo-files__blob-meta small {
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.repo-files__blob-meta code {
  overflow-wrap: anywhere;
  font-size: 11.5px;
}

.repo-files__readme-loading {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: 10px;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

@media (max-width: 900px) {
  .repo-files__row {
    grid-template-columns: minmax(0, 1fr) 84px 72px;
  }

  .repo-files__row > :nth-child(4),
  .repo-files__row > :nth-child(5) {
    display: none;
  }

  .repo-files__blob-layout--with-tree {
    grid-template-columns: 1fr;
  }

  .repo-files__side-tree {
    border-right: 0;
    border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  }

  .repo-files__side-tree :deep(.dataset-file-tree__list) {
    max-height: 200px;
  }

  .repo-files__blob-meta {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 599px) {
  .repo-files__version-select,
  .repo-files__search {
    width: 100%;
    max-width: none;
  }

  .repo-files__actions {
    width: 100%;
    justify-content: flex-end;
  }

  .repo-files__empty-box {
    padding: 16px;
  }

  .repo-files__commit-bar,
  .repo-files__row,
  .repo-files__blob-meta {
    padding-inline: 16px;
  }

  .repo-files__blob-meta {
    grid-template-columns: 1fr;
  }
}
</style>
