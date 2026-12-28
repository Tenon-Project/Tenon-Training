<template>
  <div class="repo-files">
    <div class="repo-files__toolbar">
      <div class="repo-files__refs">
        <v-btn :icon="showSideTree ? 'mdi-dock-left' : 'mdi-file-tree-outline'" size="small" variant="outlined" rounded="lg"
          :aria-label="showSideTree ? t('training_core.datasetDetail.files.hideTree', '收起文件树') : t('training_core.datasetDetail.files.showTree', '展开文件树')"
          :title="showSideTree ? t('training_core.datasetDetail.files.hideTree', '收起文件树') : t('training_core.datasetDetail.files.showTree', '展开文件树')"
          :aria-expanded="showSideTree" @click="showSideTree = !showSideTree" />
        <slot name="branch-selector" :allow-navigation="allowNavigation" />
        <v-select v-if="versionOptions.length" :model-value="activeVersionId" :items="compactVersionOptions"
          item-title="title" item-value="value" :label="t('training_core.datasetDetail.fields.version', '版本')"
          variant="outlined" density="compact" hide-details class="repo-files__version-select" @update:model-value="onVersionSelect" />
      </div>
      <v-text-field v-if="!showSideTree" v-model="fileFilter" :placeholder="t('training_core.datasetDetail.files.goToFile', '跳转到文件 / 按路径筛选...')"
        prepend-inner-icon="mdi-magnify" variant="outlined" density="compact" hide-details clearable class="repo-files__search" />
      <div class="repo-files__actions">
        <v-btn v-if="activeVersionId && !selectedFile" size="small" variant="text" prepend-icon="mdi-open-in-new"
          @click="emit('open-explorer', activeVersionId, currentPrefix)">{{ t('training_core.datasetDetail.files.openStandalone', '独立浏览器') }}</v-btn>
        <v-btn icon="mdi-refresh" size="small" variant="text" :loading="filesLoading" :aria-label="t('training_core.common.actions.refresh', '刷新')"
          :title="t('training_core.common.actions.refresh', '刷新')" @click="refreshFiles" />
      </div>
    </div>

    <v-alert v-if="filesError" type="error" variant="tonal" density="compact" class="mb-3">
      {{ filesError }}
      <template #append><v-btn size="small" variant="text" @click="refreshFiles">{{ t('training_core.datasetDetail.errors.retry', '重试') }}</v-btn></template>
    </v-alert>
    <div v-if="!activeVersionId" class="repo-files__empty">
      <v-icon size="32" color="medium-emphasis">mdi-folder-outline</v-icon>
      <p>{{ t('training_core.datasetDetail.files.noVersion', '当前分支尚未包含版本，上传首个版本后即可在此浏览与预览数据文件。') }}</p>
      <v-btn v-if="canWrite" color="primary" variant="tonal" prepend-icon="mdi-upload" @click="emit('upload')">{{ t('training_core.datasetDetail.actions.uploadFirstVersion', '上传首个版本') }}</v-btn>
    </div>

    <div v-else class="repo-files__layout" :class="{ 'repo-files__layout--with-tree': showSideTree }">
      <aside v-if="showSideTree" class="repo-files__side-tree" :aria-label="t('training_core.datasetResourceExplorer.sections.tree', '目录树')">
        <div class="repo-files__tree-header">
          <strong>{{ t('training_core.datasetDetail.files.filesLabel', '文件') }}</strong>
          <div class="d-flex">
          <v-btn icon="mdi-crosshairs-gps" size="x-small" variant="text" :aria-label="t('training_core.datasetDetail.files.locateFile', '定位当前文件')" :title="t('training_core.datasetDetail.files.locateFile', '定位当前文件')" @click="locateCurrent" />
          <v-btn icon="mdi-arrow-collapse-vertical" size="x-small" variant="text" :aria-label="t('training_core.datasetDetail.files.collapseAll', '收起所有目录')" :title="t('training_core.datasetDetail.files.collapseAll', '收起所有目录')" @click="collapseTree" />
          </div>
        </div>
        <v-text-field v-model="fileFilter" :placeholder="t('training_core.datasetDetail.files.findFile', '查找文件...')"
          prepend-inner-icon="mdi-magnify" variant="outlined" density="compact" hide-details clearable class="repo-files__search" />
        <div ref="treeScrollRef" class="repo-files__tree-scroll" role="region" :aria-label="t('training_core.datasetDetail.files.filesLabel', '文件')" tabindex="0">
          <button v-if="!normalizedFilter" type="button" class="repo-files__tree-root" :class="{ 'is-selected': !currentPrefix && !selectedFile }" @click="openDirectory('')">
            <v-icon size="17">mdi-folder-outline</v-icon>{{ t('training_core.datasetDetail.files.root', '根目录') }}
          </button>
          <template v-for="row in treeRows" :key="row.key">
            <button v-if="row.more" type="button" class="repo-files__tree-more" :style="{ paddingInlineStart: (row.depth * 14 + 24) + 'px' }" @click="showMoreTree(row.parent)">
              {{ t('training_core.datasetDetail.files.showMoreCount', '显示更多（剩余 {count} 项）', { count: row.remaining ?? 0 }) }}
            </button>
            <div v-else class="repo-files__tree-row" :data-tree-path="row.entry.path" :class="{ 'is-selected': selectedFile?.path === row.entry.path || (!selectedFile && currentPrefix === row.entry.path) }"
              :style="{ paddingInlineStart: (row.depth * 14 + 3) + 'px' }">
              <button v-if="row.entry.type === 'dir' && !normalizedFilter" type="button" class="repo-files__tree-toggle"
                :aria-expanded="expandedDirectories.has(row.entry.path)" :aria-label="(expandedDirectories.has(row.entry.path) ? t('training_core.datasetDetail.files.collapseFolder', '收起目录') : t('training_core.datasetDetail.files.expandFolder', '展开目录')) + ' ' + fileBaseName(row.entry.path)"
                @click="toggleDirectory(row.entry.path)">
                <v-icon size="16">{{ expandedDirectories.has(row.entry.path) ? 'mdi-chevron-down' : 'mdi-chevron-right' }}</v-icon>
              </button>
              <span v-else class="repo-files__tree-spacer" aria-hidden="true"></span>
              <button type="button" class="repo-files__tree-name" :aria-current="selectedFile?.path === row.entry.path || (!selectedFile && currentPrefix === row.entry.path) ? 'true' : undefined" :title="row.entry.path"
                @click="row.entry.type === 'dir' ? openDirectory(row.entry.path) : openFile(row.entry)">
                <v-icon size="16" :color="row.entry.type === 'dir' ? 'primary' : undefined">{{ row.entry.type === 'dir' ? (expandedDirectories.has(row.entry.path) ? 'mdi-folder-open-outline' : 'mdi-folder-outline') : iconFor(row.entry).icon }}</v-icon>
                <span>{{ normalizedFilter ? row.entry.path : fileBaseName(row.entry.path) }}</span>
              </button>
            </div>
          </template>
          <p v-if="normalizedFilter && !treeRows.length" class="repo-files__tree-empty">{{ t('training_core.datasetDetail.files.noSearchMatch', '当前筛选条件下未找到匹配文件') }}</p>
          <v-progress-linear v-if="filesLoading" indeterminate height="2" />
        </div>
      </aside>

      <main class="repo-files__main">
        <nav class="repo-files__breadcrumb" :aria-label="t('training_core.datasetDetail.breadcrumbAria', '当前位置')">
          <button type="button" @click="openDirectory('')"><v-icon size="16">mdi-folder-outline</v-icon>{{ t('training_core.datasetDetail.files.root', '根目录') }}</button>
          <template v-for="part in breadcrumbParts" :key="part.path">
            <v-icon size="14" aria-hidden="true">mdi-chevron-right</v-icon><button type="button" @click="openDirectory(part.path)">{{ part.name }}</button>
          </template>
          <template v-if="selectedFile"><v-icon size="14">mdi-chevron-right</v-icon><strong :title="selectedFile.path">{{ fileBaseName(selectedFile.path) }}</strong></template>
        </nav>

        <template v-if="!selectedFile">
          <div class="repo-files__box">
            <div v-if="activeVersion" class="repo-files__commit-bar">
              <div class="repo-files__commit-left"><div class="repo-files__avatar" aria-hidden="true">{{ creatorInitial }}</div><strong>{{ activeVersion.created_by_name || t('training_core.common.empty', '-') }}</strong>
                <span class="repo-files__version-badge">{{ activeVersion.version }}</span></div>
              <div class="repo-files__commit-right"><span>{{ formatDateTime(activeVersion.created_at) }}</span><button type="button" class="repo-files__commit-count" @click="emit('view-versions')"><v-icon size="16">mdi-history</v-icon>{{ t('training_core.datasetDetail.files.commitCount', '{count} 个版本', { count: versionsCount }) }}</button></div>
            </div>
            <v-progress-linear v-if="filesLoading" indeterminate height="2" />
            <div v-if="!filesLoading && !visibleRows.length && !folderErrors.has(activeFolder) && !pendingFolders.has(activeFolder)" class="repo-files__empty-list">{{ normalizedFilter ? t('training_core.datasetDetail.files.noSearchMatch', '当前筛选条件下未找到匹配文件') : t('training_core.datasetDetail.overview.noFiles', '当前版本暂无文件索引') }}</div>
            <div v-else class="repo-files__directory" role="region" tabindex="0" :aria-label="t('training_core.datasetDetail.files.filesLabel', '文件')">
              <table class="repo-files__table">
                <thead><tr><th scope="col">{{ t('training_core.datasetResourceExplorer.table.name', '名称') }}</th><th scope="col">{{ t('training_core.datasetResourceExplorer.table.size', '大小') }}</th><th scope="col">{{ t('training_core.datasetResourceExplorer.table.indexedAt', '索引时间') }}</th></tr></thead>
                <tbody>
                  <tr v-if="currentPrefix && !normalizedFilter"><td><button class="repo-files__row--item" @click="openDirectory(parentPrefix)"><v-icon size="17" color="primary">mdi-folder-arrow-up-outline</v-icon><span>..</span></button></td><td></td><td></td></tr>
                  <tr v-for="entry in visibleRows" :key="entry.path">
                    <td><button type="button" class="repo-files__row--item" :title="entry.path" @click="entry.type === 'dir' ? openDirectory(entry.path) : openFile(entry)"><v-icon size="18" :color="entry.type === 'dir' ? 'primary' : undefined">{{ iconFor(entry).icon }}</v-icon><span class="repo-files__entry-label">{{ entryDisplayName(entry) }}</span></button></td>
                    <td>{{ entry.type === 'dir' ? '-' : formatSize(entry.size_bytes) }}</td><td>{{ entry.type === 'dir' ? '-' : formatDateTime(entry.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
              <v-btn v-if="folderErrors.has(activeFolder)" block variant="text" @click="fetchFolder(activeFolder, true)">{{ t('training_core.common.retry', '重试') }}</v-btn>
              <v-btn v-else-if="pendingFolders.has(activeFolder) || (moreAvailable && directoryRows.length <= visibleRows.length)" block variant="text" :loading="pendingFolders.has(activeFolder)" @click="fetchFolder(activeFolder, true)">{{ t('training_core.datasetFileTree.more', '加载更多') }}</v-btn>
              <v-btn v-if="directoryRows.length > visibleRows.length" block variant="text" size="small" @click="directoryLimit += 160">{{ t('training_core.datasetDetail.files.showMoreCount', '显示更多（剩余 {count} 项）', { count: directoryRows.length - visibleRows.length }) }}</v-btn>
            </div>
          </div>
          <div v-if="folderReadmeEntry && !normalizedFilter" class="mt-4">
            <div v-if="readmeLoading" class="repo-files__readme-loading"><v-progress-circular indeterminate size="18" width="2" color="primary" />{{ t('training_core.datasetDetail.card.loadingReadme', '正在加载说明文档...') }}</div>
            <DatasetCardMarkdown v-else-if="readmeContent !== null" :source="readmeContent" :title="folderReadmeEntry.path">
              <template #actions><v-btn size="small" variant="text" prepend-icon="mdi-file-eye-outline" @click="openFile(folderReadmeEntry)">{{ t('training_core.datasetDetail.card.openFile', '打开文件') }}</v-btn></template>
            </DatasetCardMarkdown>
          </div>
        </template>

        <section v-else class="repo-files__box repo-files__file">
          <header class="repo-files__file-header">
            <div class="repo-files__file-identity">
              <v-icon size="20">{{ iconFor(selectedFile).icon }}</v-icon>
              <div><strong>{{ fileBaseName(selectedFile.path) }}</strong><span>{{ formatSize(selectedFile.size_bytes) }} · {{ selectedFile.mime_type || 'application/octet-stream' }}</span></div>
            </div>
            <div v-if="editorOpen" class="repo-files__file-actions">
              <v-btn size="small" variant="text" :disabled="saving" @click="cancelEditor">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
              <v-btn size="small" color="primary" variant="flat" :loading="saving" :disabled="!canSave" @click="saveEditor">{{ t('training_core.datasetDetail.files.saveVersion', '保存新版本') }}</v-btn>
            </div>
            <div v-else class="repo-files__file-actions">
              <span v-if="canWrite" :title="editDisabledReason"><v-btn size="small" variant="tonal" color="primary" prepend-icon="mdi-pencil-outline" :disabled="!canEditFile" :title="editDisabledReason" @click="openEditor">{{ t('training_core.datasetDetail.files.editFile', '编辑') }}</v-btn></span>
              <v-btn v-if="viewerRef?.canCopyContent" icon="mdi-content-copy" size="small" variant="text" :aria-label="t('training_core.datasetFileViewer.actions.copyContent', '复制内容')" :title="t('training_core.datasetFileViewer.actions.copyContent', '复制内容')" @click="copySelectedContent" />
              <v-btn icon="mdi-link-variant" size="small" variant="text" :loading="copyingPath" :aria-label="t('training_core.datasetResourceExplorer.actions.copyPath', '复制路径')" :title="t('training_core.datasetResourceExplorer.actions.copyPath', '复制路径')" @click="copySelectedPath" />
              <v-btn icon="mdi-open-in-new" size="small" variant="text" :disabled="!canAccessFile" :aria-label="t('training_core.datasetResourceExplorer.actions.openWindow', '在新窗口查看')" :title="t('training_core.datasetResourceExplorer.actions.openWindow', '在新窗口查看')" @click="viewerRef?.openInNewWindow()" />
              <v-btn icon="mdi-download" size="small" variant="text" :disabled="!canAccessFile" :aria-label="t('training_core.datasetResourceExplorer.actions.download', '下载')" :title="t('training_core.datasetResourceExplorer.actions.download', '下载')" @click="viewerRef?.doDownload()" />
            </div>
          </header>
          <div v-if="canWrite && candidateText && !headEditable" class="repo-files__readonly">{{ editDisabledReason }}</div>
          <div v-if="editorOpen && editContext" class="repo-edit">
            <div class="repo-edit__bar">
              <v-text-field v-model="newVersion" :label="t('training_core.datasetDetail.files.newVersion', '新版本号')" variant="outlined" density="compact" maxlength="100" hide-details :disabled="saving" class="repo-edit__version" />
              <span class="repo-edit__metrics" :class="{ 'text-error': editBytes > 1024 * 1024 }">{{ editLineCount }} {{ t('training_core.datasetDetail.files.lines', '行') }} · {{ formatSize(editBytes) }}</span>
            </div>
            <v-alert v-if="mixedLineEndings" type="warning" variant="tonal" density="compact" class="mx-3 mb-2">{{ t('training_core.datasetDetail.files.mixedLineEndings', '原文件含混合换行符，修改后的文本将采用 LF 换行。原版本不会改变。') }}</v-alert>
            <v-alert v-if="editError" type="error" variant="tonal" density="compact" class="mx-3 mb-2">{{ editError }}</v-alert>
            <PluginCodeEditor v-model="editText" class="repo-edit__editor" :language="editorLanguage" :height="460" :read-only="saving" :inline-completion="false" :aria-label="t('training_core.datasetDetail.files.fileContent', '文件内容')" />
          </div>
          <DatasetFileViewer v-else ref="viewerRef" :key="activeVersionId + ':' + selectedFile.path"
            embedded-browser :project-id="projectId" :dataset-id="datasetId" :version-id="activeVersionId"
            :file-path="selectedFile.path" :mime-type="selectedFile.mime_type" :blob-hash="selectedFile.blob_hash" :size-bytes="selectedFile.size_bytes" />
        </section>
      </main>
    </div>

  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch, nextTick, onBeforeUnmount } from 'vue'
import { useTrainingApi, trainingApiErrorMessage } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { fetchDatasetFileBlob } from '../composables/useDatasetFilePreview.ts'
import { formatDateTime, formatSize } from '../composables/useFormatting.ts'
import { findReadmeEntry, presentDatasetFile } from '../utils/datasetFileIcons.ts'
import { parseExactDatasetFile } from '../utils/datasetFileList.ts'
import DatasetCardMarkdown from './DatasetCardMarkdown.vue'
import DatasetFileViewer from './DatasetFileViewer.vue'
import { PluginCodeEditor } from '@tenon/plugin-ui'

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
  copyTextContent: () => Promise<boolean>
  canCopyContent: boolean
  editableText: string | null
  canEditText: boolean
}

const props = withDefaults(defineProps<{
  projectId: string
  datasetId: string
  activeVersionId: string
  activeVersion: RepoVersionSummary | null
  versionOptions: SelectOption[]
  files: RepoFileEntry[]
  rootTotal?: number
  filesLoading?: boolean
  filesError?: string
  versionsCount?: number
  canWrite?: boolean
  branchId?: string
  branchName?: string
  branchLocked?: boolean
  branchVerified?: boolean
  headVersionId?: string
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
  edited: [version: { id: string; branch_id?: string; version?: string }, path: string]
}>()

const { httpClient, apiCall, showSuccess, showError, confirm } = useTrainingApi()
const { t } = useTrainingI18n()

const currentPrefix = ref(props.initialPrefix || '')
const selectedFile = ref<RepoFileEntry | null>(null)
const fileFilter = ref('')
const showSideTree = ref(true)
const copyingPath = ref(false)
const viewerRef = ref<ViewerExpose | null>(null)
const compactVersionOptions = computed(() => props.versionOptions.map(option => ({ ...option, title: option.title.split(' · ')[0] || option.title })))
const canAccessFile = computed(() => Boolean(selectedFile.value && viewerRef.value?.canAccessFile))

const readmeContent = ref<string | null>(null)
const readmeLoading = ref(false)
let readmeSerial = 0

const normalizedFilter = computed(() => (fileFilter.value ?? '').trim().toLowerCase())
const activeFolder = computed(() => normalizedFilter.value ? '$search' : currentPrefix.value)
const directoryLimit = ref(160)
type FolderPage = { list: RepoFileEntry[]; page: number; total: number }
const folders = ref<Record<string, FolderPage>>({})
const resolvedTarget = ref<RepoFileEntry | null>(null)
let targetSerial = 0
const loadedFiles = computed(() => [...props.files, ...Object.entries(folders.value).flatMap(([key, folder]) => key === '$search' ? [] : folder.list), ...(resolvedTarget.value ? [resolvedTarget.value] : [])])
const pendingFolders = ref(new Set<string>())
const folderErrors = ref(new Set<string>())
let generation = 0
let searchSerial = 0
function folderSize(prefix: string) {
  return folders.value[prefix]?.total ?? (prefix ? 0 : props.rootTotal ?? props.files.length)
}
const moreAvailable = computed(() => folderSize(activeFolder.value) > directoryRows.value.length)
async function fetchFolder(prefix: string, more = false) {
  const previous = folders.value[prefix]
  if (!props.activeVersionId || pendingFolders.value.has(prefix) || (!more && (!prefix || previous))) return
  const searching = prefix === '$search'
  const serial = generation
  const querySerial = searchSerial
  const current = () => serial === generation && (!searching || querySerial === searchSerial)
  const page = (previous?.page ?? (prefix ? 0 : 1)) + 1
  pendingFolders.value.add(prefix)
  folderErrors.value.delete(prefix)
  try {
    const url = trainingEndpoints.datasets.versionTree(props.projectId, props.datasetId, props.activeVersionId)
    const response = await apiCall<FolderPage>(c => c.get<FolderPage>(url, {
      params: { prefix: searching ? '' : prefix, recursive: searching, page, page_size: 200,
        search: searching ? normalizedFilter.value : undefined },
    }), { silent: true })
    if (!current()) return
    if (!response || !Array.isArray(response.list)) throw new Error()
    folders.value[prefix] = { list: [...(previous?.list ?? []), ...response.list], total: response.total, page }
    if (more) directoryLimit.value += 200
  } catch {
    if (current()) folderErrors.value.add(prefix)
  } finally {
    if (current()) pendingFolders.value.delete(prefix)
  }
}
watch(() => [props.files, props.projectId, props.datasetId, props.activeVersionId], () => {
  generation++
  folders.value = {}
  pendingFolders.value.clear()
  folderErrors.value.clear()
  void fetchFolder(activeFolder.value)
}, { immediate: true })
watch(currentPrefix, prefix => void fetchFolder(prefix))
const expandedDirectories = ref(new Set<string>())
const treeScrollRef = ref<HTMLElement | null>(null)
const treeLimits = ref<Record<string, number>>({})

const creatorInitial = computed(() => {
  const name = (props.activeVersion?.created_by_name || 'D').trim()
  return (name[0] || 'D').toUpperCase()
})

const parentPrefix = computed(() => {
  const clean = currentPrefix.value.replace(/\/+$/, '')
  const sep = clean.lastIndexOf('/')
  return sep >= 0 ? clean.slice(0, sep + 1) : ''
})

const normalizePath = (value: string) => value.replace(/^\/+|\/+$/g, '')
const treeIndex = computed(() => {
  const directories = new Map<string, Map<string, RepoFileEntry>>()
  const insert = (parent: string, entry: RepoFileEntry) => {
    let children = directories.get(parent)
    if (!children) { children = new Map(); directories.set(parent, children) }
    if (!children.has(entry.path) || entry.type === 'file') children.set(entry.path, entry)
  }
  for (const item of loadedFiles.value) {
    const normalized = normalizePath(item.path)
    if (!normalized) continue
    const parts = normalized.split('/')
    let prefix = ''
    for (let i = 0; i < parts.length - 1; i++) {
      const parent = prefix
      prefix += parts[i] + '/'
      insert(parent, { path: prefix, type: 'dir', size_bytes: 0, mime_type: '' })
    }
    insert(prefix, { ...item, path: item.type === 'dir' ? normalized + '/' : normalized })
  }
  return new Map([...directories].map(([key, values]) => [key, [...values.values()].sort((a,b) => a.type !== b.type ? a.type === 'dir' ? -1 : 1 : a.path.localeCompare(b.path))]))
})
const currentDirectoryEntries = computed(() => treeIndex.value.get(currentPrefix.value) || [])
const allMatches = computed(() => folders.value['$search']?.list ?? (normalizedFilter.value ? loadedFiles.value.filter(item => item.path.toLowerCase().includes(normalizedFilter.value)) : []))
const directoryRows = computed(() => normalizedFilter.value ? allMatches.value : currentDirectoryEntries.value)
const visibleRows = computed(() => directoryRows.value.slice(0, directoryLimit.value))
type TreeRow = { key: string; entry: RepoFileEntry; depth: number; parent: string; more?: boolean; remaining?: number }
const treeRows = computed<TreeRow[]>(() => {
  if (normalizedFilter.value) {
    const limit = treeLimits.value['$search'] || 160
    const rows = allMatches.value.slice(0, limit).map(entry => ({ key: entry.path, entry, depth: 0, parent: '$search' } as TreeRow))
    const count = Math.max(allMatches.value.length, folderSize('$search'))
    if (count > limit) rows.push({ key: '$search-more', entry: { path: '', type: 'dir', size_bytes: 0, mime_type: '' }, depth: 0, parent: '$search', more: true, remaining: count - limit })
    return rows
  }
  const rows: TreeRow[] = []
  const visit = (parent: string, depth: number) => {
    const children = treeIndex.value.get(parent) || []
    const limit = treeLimits.value[parent] || 160
    let shown = children.slice(0, limit)
    // Always include the active file and its ancestor dirs, even deep in a large folder.
    const target = selectedFile.value?.path || currentPrefix.value
    const current = children.find(item => item.type === 'dir' ? target.startsWith(item.path) : target === item.path)
    if (current && !shown.some(item => item.path === current.path)) shown = [...shown, current]
    for (const entry of shown) {
      rows.push({ key: entry.path, entry, depth, parent })
      if (entry.type === 'dir' && expandedDirectories.value.has(entry.path)) visit(entry.path, depth + 1)
    }
    const total = Math.max(children.length, folderSize(parent))
    if (total > shown.length) rows.push({ key: parent + ':more', entry: { path: parent, type: 'dir', size_bytes: 0, mime_type: '' }, depth, parent, more: true, remaining: total - shown.length })
  }
  visit('', 0)
  return rows
})
const breadcrumbParts = computed(() => {
  const parts = normalizePath(currentPrefix.value).split('/').filter(Boolean)
  return parts.map((name, index) => ({ name, path: parts.slice(0, index + 1).join('/') + '/' }))
})
function toggleDirectory(path: string) {
  const next = new Set(expandedDirectories.value)
  if (next.has(path)) next.delete(path)
  else {
    next.add(path)
    void fetchFolder(path)
  }
  expandedDirectories.value = next
}
function revealPath(path: string, includeSelf = false) {
  const parts = normalizePath(path).split('/').filter(Boolean)
  const next = new Set(expandedDirectories.value)
  for (let i = 1; i < parts.length + (includeSelf ? 1 : 0); i++) next.add(parts.slice(0, i).join('/') + '/')
  expandedDirectories.value = next
}
function collapseTree() {
  expandedDirectories.value = new Set()
}
async function locateCurrent() {
  fileFilter.value = ''
  const path = selectedFile.value?.path || currentPrefix.value
  revealPath(path, !selectedFile.value)
  await nextTick()
  const row = [...(treeScrollRef.value?.querySelectorAll<HTMLElement>('[data-tree-path]') || [])].find(item => item.dataset.treePath === path)
  row?.scrollIntoView?.({ block: 'nearest' })
}
function showMoreTree(parent: string) {
  const loaded = parent === '$search' ? allMatches.value.length : treeIndex.value.get(parent)?.length ?? 0
  if (folderSize(parent) > loaded && (treeLimits.value[parent] || 160) + 160 > loaded) void fetchFolder(parent, true)
  treeLimits.value = { ...treeLimits.value, [parent]: (treeLimits.value[parent] || 160) + 160 }
}

const folderReadmeEntry = computed(() => findReadmeEntry(loadedFiles.value, currentPrefix.value))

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

async function openDirectory(prefix: string): Promise<void> {
  if (editorOpen.value && !await allowNavigation()) return
  ++targetSerial
  currentPrefix.value = normalizePath(prefix) ? normalizePath(prefix) + '/' : ''
  selectedFile.value = null
  fileFilter.value = ''
  directoryLimit.value = 160
  revealPath(currentPrefix.value, true)
}

async function openFile(entry: RepoFileEntry): Promise<void> {
  if (editorOpen.value && entry.path === selectedFile.value?.path) return
  if (editorOpen.value && !await allowNavigation()) return
  if (entry.type === 'dir') {
    openDirectory(entry.path)
    return
  }
  ++targetSerial
  const clean = entry.path.replace(/^\/+/, '')
  const sep = clean.lastIndexOf('/')
  currentPrefix.value = sep >= 0 ? clean.slice(0, sep + 1) : ''
  selectedFile.value = entry
  fileFilter.value = ''
  revealPath(clean)
}

async function navigateToTarget(targetPath: string, isDir = false): Promise<void> {
  if (!targetPath || isDir || targetPath.endsWith('/')) {
    await openDirectory(targetPath)
    return
  }
  const matched = loadedFiles.value.find(item => item.path === targetPath && item.type === 'file')
  if (matched) {
    await openFile(matched)
    return
  }
  if (!props.projectId || !props.datasetId || !props.activeVersionId) return
  const serial = ++targetSerial
  const identity = [props.projectId, props.datasetId, props.activeVersionId]
  const current = () => serial === targetSerial && identity.every((id, index) => id === [props.projectId, props.datasetId, props.activeVersionId][index])
  try {
    const response = await apiCall<unknown>(c => c.get(trainingEndpoints.datasets.versionTree(identity[0], identity[1], identity[2]), {
      params: { path: targetPath, recursive: true, page: 1, page_size: 1 },
    }), { silent: true })
    if (!current()) return
    const file = parseExactDatasetFile(response, targetPath)
    if (file) {
      resolvedTarget.value = file
      await openFile(file)
      return
    }
  } catch {
    if (!current()) return
  }
  if (current()) {
    showError(t('training_core.datasetDetail.errors.filesLoadFailed', '文件索引加载失败，请重试'))
    const sep = targetPath.lastIndexOf('/')
    await openDirectory(sep >= 0 ? targetPath.slice(0, sep + 1) : '')
  }
}

defineExpose({ navigateToTarget, allowNavigation })

async function onVersionSelect(val: unknown): Promise<void> {
  if (val === props.activeVersionId) return
  if (editorOpen.value && !await allowNavigation()) return
  if (typeof val === 'string' && val) {
    selectedFile.value = null
    currentPrefix.value = ''
    emit('update:versionId', val)
  }
}

async function refreshFiles() {
  if (editorOpen.value && !await allowNavigation()) return
  emit('refresh-files')
}
async function copySelectedContent(): Promise<void> {
  if (!viewerRef.value?.canCopyContent) return
  if (await viewerRef.value.copyTextContent()) showSuccess(t('training_core.common.actions.copied', '已复制'))
  else showError(t('training_core.credField.actions.copyFailed', '复制失败'))
}

async function copySelectedPath(): Promise<void> {
  const filePath = selectedFile.value?.path
  if (!filePath || copyingPath.value || !navigator.clipboard) return
  copyingPath.value = true
  try {
    await navigator.clipboard.writeText(filePath)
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

const editableSuffix = /\.(?:txt|yaml|yml|json|jsonl|ndjson|md|markdown|rst|csv|tsv|toml|ini|cfg|conf|xml|html|htm|py|js|ts|sh|css|sql|log|properties)$/i
const editableBasename = /^(?:readme|license|copying|\.gitignore|\.gitattributes)$/i
const candidateText = computed(() => Boolean(selectedFile.value && !selectedFile.value.is_symlink && (editableSuffix.test(selectedFile.value.path) || editableBasename.test(fileBaseName(selectedFile.value.path)))))
const headEditable = computed(() => Boolean(props.canWrite && props.branchVerified && !props.branchLocked
  && props.activeVersionId && props.activeVersionId === props.headVersionId))
const editorOriginal = computed(() => selectedFile.value?.size_bytes === 0 && viewerRef.value?.canAccessFile ? '' : viewerRef.value?.canEditText && typeof viewerRef.value?.editableText === 'string' ? viewerRef.value.editableText : null)
const canEditFile = computed(() => headEditable.value && candidateText.value && selectedFile.value!.size_bytes <= 1024 * 1024 && editorOriginal.value !== null)
const editDisabledReason = computed(() => {
  if (!props.branchVerified) return t('training_core.datasetDetail.files.branchUnverified', '暂时无法确认当前分支')
  if (props.branchLocked) return t('training_core.datasetDetail.files.branchLocked', '当前分支已锁定')
  if (!headEditable.value) return t('training_core.datasetDetail.files.historicalReadonly', '历史版本只读，请切换到当前分支最新版本后编辑')
  if (!canEditFile.value) return t('training_core.datasetDetail.files.notEditable', '只有完整、有效 UTF-8 且不超过 1 MiB 的普通文本可编辑')
  return t('training_core.datasetDetail.files.editFile', '编辑')
})
const editorOpen = ref(false)
const editorLanguage = computed(() => {
  const name = (editContext.value?.path || '').split('/').pop()?.toLowerCase() || ''
  if (name === 'readme') return 'markdown'
  if (name === 'dockerfile') return 'dockerfile'
  const extension = name.split('.').pop() || ''
  const languages: Record<string, string> = { yaml:'yaml', yml:'yaml', json:'json', md:'markdown', markdown:'markdown', py:'python', js:'javascript', ts:'typescript', sh:'shell', ini:'ini', cfg:'ini', xml:'xml', html:'html', htm:'html', css:'css', sql:'sql' }
  return languages[extension] || 'plaintext'
})
const saving = ref(false)
const editText = ref('')
const newVersion = ref('')
const editError = ref('')
const editContext = ref<{ datasetId: string; versionId: string; branchId: string; path: string; original: string } | null>(null)
const mixedLineEndings = computed(() => {
  const original = editContext.value?.original || ''
  const remainder = original.replace(/\r\n/g, '')
  return [original.includes('\r\n'), remainder.includes('\n'), remainder.includes('\r')].filter(Boolean).length > 1
})
const serializedText = computed(() => {
  const original = editContext.value?.original || ''
  const remainder = original.replace(/\r\n/g, '')
  let text = editText.value.replace(/\r\n|\r/g, '\n')
  if (original.includes('\r\n') && !remainder.includes('\n') && !remainder.includes('\r')) text = text.replace(/\n/g, '\r\n')
  else if (!original.includes('\r\n') && !original.includes('\n') && original.includes('\r')) text = text.replace(/\n/g, '\r')
  if (original.startsWith('\uFEFF') && !text.startsWith('\uFEFF')) text = '\uFEFF' + text
  return text
})
const editBytes = computed(() => new TextEncoder().encode(serializedText.value).byteLength)
const editLineCount = computed(() => editText.value.split('\n').length)
const draftDirty = computed(() => Boolean(editorOpen.value && editContext.value && editText.value !== editContext.value.original.replace(/\r\n|\r/g, '\n')))
const canSave = computed(() => Boolean(editContext.value && newVersion.value.trim() && newVersion.value.length <= 100
  && editText.value !== editContext.value.original.replace(/\r\n|\r/g, '\n') && serializedText.value !== editContext.value.original && editBytes.value <= 1024 * 1024 && !saving.value))
function suggestVersion() {
  const previous = props.activeVersion?.version || ''
  const existing = new Set(props.versionOptions.map(option => option.title.split(' · ')[0]))
  const match = /^v(\d+)$/.exec(previous)
  if (match) {
    let next = Number(match[1]) + 1
    while (existing.has('v' + next)) next++
    return 'v' + next
  }
  const base = 'edit-' + new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)
  let candidate = base, n = 2
  while (existing.has(candidate)) candidate = `${base}-${n++}`
  return candidate
}
function openEditor() {
  if (!canEditFile.value || !selectedFile.value || editorOriginal.value === null) return
  editContext.value = { datasetId: props.datasetId, versionId: props.activeVersionId, branchId: props.branchId || '', path: selectedFile.value.path, original: editorOriginal.value }
  editText.value = editContext.value.original.replace(/\r\n|\r/g, '\n')
  newVersion.value = suggestVersion()
  editError.value = ''
  editorOpen.value = true
}
async function allowNavigation(): Promise<boolean> {
  if (!editorOpen.value) return true
  if (saving.value) return false
  if (draftDirty.value) {
    if (!await confirm(t('training_core.datasetDetail.files.discardEdit', '放弃文件修改？'), t('training_core.datasetDetail.files.discardDescription', '未保存的内容将丢失。'), 'warning')) return false
  }
  editorOpen.value = false
  editContext.value = null
  return true
}
async function cancelEditor() { await allowNavigation() }
async function saveEditor() {
  const current = editContext.value
  if (!current || !canSave.value) return
  if (!headEditable.value || current.versionId !== props.activeVersionId || current.datasetId !== props.datasetId || current.branchId !== (props.branchId || '')) {
    editError.value = t('training_core.datasetDetail.files.staleEdit', '当前分支或版本已变化，请取消编辑并重新打开文件。')
    return
  }
  saving.value = true
  editError.value = ''
  try {
    const result = await apiCall<{ id: string; version?: string; branch_id?: string }>(client => client.post(
      trainingEndpoints.datasets.editVersionFile(current.datasetId, current.versionId),
      { branch_id: current.branchId, path: current.path, content: serializedText.value, version: newVersion.value.trim() },
    ), { silent: true })
    if (!result?.id) throw new Error(t('training_core.datasetDetail.files.saveFailed', '文件保存失败'))
    editorOpen.value = false
    showSuccess(t('training_core.datasetDetail.files.savedVersion', '修改已保存为新版本'))
    emit('edited', result, current.path)
    editContext.value = null
  } catch (error) {
    editError.value = trainingApiErrorMessage(error, t('training_core.datasetDetail.files.saveFailed', '文件保存失败'))
  } finally { saving.value = false }
}
function beforeUnload(event: BeforeUnloadEvent) {
  if (draftDirty.value || saving.value) { event.preventDefault(); event.returnValue = '' }
}
watch(() => draftDirty.value || saving.value, active => {
  if (active) window.addEventListener('beforeunload', beforeUnload)
  else window.removeEventListener('beforeunload', beforeUnload)
})
onBeforeUnmount(() => { ++readmeSerial; ++targetSerial; ++generation; window.removeEventListener('beforeunload', beforeUnload) })

watch(() => [props.activeVersionId, folderReadmeEntry.value?.path], () => {
  void loadFolderReadme()
}, { immediate: true })

watch(() => [props.projectId, props.datasetId, props.activeVersionId], () => {
  ++targetSerial
  resolvedTarget.value = null
  selectedFile.value = null
  currentPrefix.value = ''
  expandedDirectories.value = new Set()
  treeLimits.value = {}
  directoryLimit.value = 160
  editorOpen.value = false
})
watch(normalizedFilter, (query, _, cleanup) => {
  searchSerial++
  delete folders.value['$search']
  pendingFolders.value.delete('$search')
  folderErrors.value.delete('$search')
  if (!query) return
  const timer = setTimeout(() => void fetchFolder('$search'), 250)
  cleanup(() => clearTimeout(timer))
})
watch(normalizedFilter, query => { directoryLimit.value = 160; treeLimits.value = { ...treeLimits.value, '$search':160 }; if (query && !showSideTree.value && !editorOpen.value) selectedFile.value = null })
watch(() => [props.projectId, props.datasetId, props.activeVersionId, props.initialPrefix, props.initialFilePath], () => {
  if (props.initialFilePath) {
    void navigateToTarget(props.initialFilePath)
  } else if (props.initialPrefix && !selectedFile.value) {
    void openDirectory(props.initialPrefix)
  }
}, { immediate: true })
</script>


<style scoped>
.repo-files { min-inline-size:0; container: repo-browser / inline-size; }
.repo-files__toolbar,.repo-files__refs,.repo-files__actions,.repo-files__file-actions,.repo-files__commit-left,.repo-files__commit-right { display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
.repo-files__toolbar { padding-block-start:10px; margin-block-end:14px; justify-content:space-between; }
.repo-files__version-select { inline-size:180px; }
.repo-files__search { min-inline-size:0; inline-size:100%; }
.repo-files__toolbar > .repo-files__search { flex:1 1 200px; max-inline-size:320px; }
.repo-files__actions { margin-inline-start:auto; }
.repo-files__layout { display:grid; grid-template-columns:minmax(0,1fr); gap:16px; align-items:start; }
.repo-files__layout--with-tree { grid-template-columns:minmax(190px,270px) minmax(0,1fr); }
.repo-files__side-tree { position:sticky; inset-block-start:12px; border:1px solid rgba(var(--v-theme-on-surface),.13); border-radius:8px; background:rgb(var(--v-theme-surface)); padding:10px; min-inline-size:0; }
.repo-files__tree-header { display:flex; align-items:center; justify-content:space-between; margin-block-end:8px; font-size:14px; }
.repo-files__tree-scroll { margin-block-start:8px; max-block-size:min(65dvh,650px); overflow:auto; scrollbar-gutter:stable; overscroll-behavior:contain; padding-block-end:4px; }
.repo-files__tree-root,.repo-files__tree-name,.repo-files__tree-toggle,.repo-files__tree-more { border:0; background:transparent; color:rgb(var(--v-theme-on-surface)); cursor:pointer; font-size:13px; text-align:start; min-block-size:30px; border-radius:5px; }
.repo-files__tree-root { display:flex; align-items:center; gap:8px; font-weight:600; padding:5px 10px; inline-size:100%; }
.repo-files__tree-row { display:flex; align-items:center; gap:2px; min-inline-size:0; border-radius:5px; }
.repo-files__tree-row:hover,.repo-files__tree-root:hover { background:rgba(var(--v-theme-primary),.06); }
.repo-files__tree-row.is-selected,.repo-files__tree-root.is-selected { background:rgba(var(--v-theme-primary),.12); color:rgb(var(--v-theme-primary)); }
.repo-files__tree-row.is-selected .repo-files__tree-name { color:rgb(var(--v-theme-primary)); font-weight:650; }
.repo-files__tree-toggle,.repo-files__tree-spacer { flex:0 0 24px; display:flex; align-items:center; justify-content:center; }
.repo-files__tree-toggle:hover { background:rgba(var(--v-theme-on-surface),.09); }
.repo-files__tree-name { display:flex; align-items:center; gap:7px; flex:1; min-inline-size:0; padding:4px 7px 4px 0; }
.repo-files__tree-name span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.repo-files__tree-more { color:rgb(var(--v-theme-primary)); inline-size:100%; }
.repo-files__tree-empty { font-size:12px; color:rgba(var(--v-theme-on-surface),.66); padding:10px; }
.repo-files__main { min-inline-size:0; container: repo-main / inline-size; }
.repo-files__breadcrumb { display:flex; flex-wrap:wrap; align-items:center; gap:4px; margin-block-end:12px; font-size:14px; overflow-wrap:anywhere; min-block-size:32px; }
.repo-files__breadcrumb button { display:inline-flex; align-items:center; gap:6px; border:0; background:transparent; color:rgb(var(--v-theme-primary)); cursor:pointer; min-block-size:28px; max-inline-size:100%; overflow-wrap:anywhere; text-align:start; }
.repo-files__breadcrumb strong { font-weight:650; min-inline-size:0; }
.repo-files__box,.repo-files__empty { border:1px solid rgba(var(--v-theme-on-surface),.13); border-radius:8px; background:rgb(var(--v-theme-surface)); min-inline-size:0; }
.repo-files__commit-bar { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px; padding:11px 14px; background:rgba(var(--v-theme-surface-variant),.16); border-block-end:1px solid rgba(var(--v-theme-on-surface),.11); font-size:13px; }
.repo-files__commit-right { color:rgba(var(--v-theme-on-surface),.64); font-size:12px; }
.repo-files__avatar { display:grid; place-items:center; inline-size:24px; block-size:24px; border-radius:50%; font-weight:700; color:rgb(var(--v-theme-primary)); background:rgba(var(--v-theme-primary),.12); }
.repo-files__version-badge { background:rgba(var(--v-theme-primary),.09); color:rgb(var(--v-theme-primary)); padding:2px 7px; border-radius:5px; font-size:12px; }
.repo-files__commit-count { display:flex; align-items:center; gap:4px; border:0; background:none; font-size:12px; cursor:pointer; color:inherit; min-block-size:26px; }
.repo-files__directory { max-inline-size:100%; overflow:auto; scrollbar-gutter:stable; max-block-size:70dvh; }
.repo-files__table { border-collapse:separate; border-spacing:0; inline-size:100%; text-align:start; font-size:13px; table-layout:fixed; }
.repo-files__table thead { position:sticky; inset-block-start:0; z-index:1; background:rgb(var(--v-theme-surface)); }
.repo-files__table th { text-align:start; color:rgba(var(--v-theme-on-surface),.66); font-size:12px; font-weight:600; }
.repo-files__table th,.repo-files__table td { padding:8px 13px; border-block-end:1px solid rgba(var(--v-theme-on-surface),.09); }
.repo-files__table th:first-child { inline-size:60%; }
.repo-files__table td:not(:first-child) { color:rgba(var(--v-theme-on-surface),.65); font-size:12px; }
.repo-files__table tr:last-child td { border-block-end:0; }
.repo-files__table tbody tr:hover { background:rgba(var(--v-theme-primary),.035); }
.repo-files__row--item { display:flex; align-items:center; gap:9px; border:0; background:transparent; color:inherit; cursor:pointer; text-align:start; min-inline-size:0; inline-size:100%; min-block-size:26px; }
.repo-files__row--item:hover { color:rgb(var(--v-theme-primary)); }
.repo-files__entry-label { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.repo-files__empty-list,.repo-files__empty { display:flex; flex-direction:column; align-items:center; gap:12px; padding:32px 14px; text-align:center; color:rgba(var(--v-theme-on-surface),.67); font-size:13px; }
.repo-files__file-header { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; padding:11px 14px; border-block-end:1px solid rgba(var(--v-theme-on-surface),.11); }
.repo-files__file-identity { display:flex; align-items:center; gap:10px; min-inline-size:0; flex:1; }
.repo-files__file-identity > div { display:flex; flex-direction:column; min-inline-size:0; }
.repo-files__file-identity strong { overflow-wrap:anywhere; font-size:14px; }
.repo-files__file-identity span { color:rgba(var(--v-theme-on-surface),.63); font-size:12px; overflow-wrap:anywhere; }
.repo-files__readonly { padding:8px 14px; color:rgba(var(--v-theme-on-surface),.65); background:rgba(var(--v-theme-surface-variant),.14); font-size:12px; border-block-end:1px solid rgba(var(--v-theme-on-surface),.1); }
.repo-files__readme-loading { display:flex; align-items:center; gap:8px; padding:14px; font-size:13px; }
.repo-edit { min-inline-size:0; }
.repo-edit__bar { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; padding:12px 14px; }
.repo-edit__version { max-inline-size:200px; min-inline-size:120px; }
.repo-edit__editor { min-inline-size:0; margin:0 1px 1px; }
.repo-edit__editor :deep(.code-editor__frame) { border-radius:0 0 7px 7px; }
.repo-edit__metrics { text-align:end; color:rgba(var(--v-theme-on-surface),.6); font-size:12px; }
@container repo-browser (max-width: 760px) {
  .repo-files__layout--with-tree { grid-template-columns:minmax(0,1fr); gap:10px; }
  .repo-files__side-tree { position:static; }
  .repo-files__tree-scroll { max-block-size:210px; }
  .repo-files__refs { flex: 1 1 230px; min-inline-size:0; }
  .repo-files__refs > .v-input { flex:1 1 100px; min-inline-size:0; max-inline-size:100%; inline-size:auto; }
  .repo-files__actions { margin-inline-start:auto; }
  .repo-files__file-actions > .v-btn:not(.v-btn--icon) { min-inline-size:max-content; }
  .repo-files__file-header { align-items:flex-start; }
  .repo-files__file-identity { flex-basis:100%; }
  .repo-files__file-actions { inline-size:100%; }
  .repo-files__file-actions .v-btn,.repo-files__refs > .v-btn,.repo-files__actions .v-btn { min-height:44px; }
  .repo-files__file-actions .v-btn--icon,.repo-files__refs > .v-btn--icon,.repo-files__actions .v-btn--icon { min-width:44px; }
}
@container repo-main (max-width: 540px) {
  .repo-files__table th:first-child { inline-size:70%; }
  .repo-files__table th:last-child,.repo-files__table td:last-child { display:none; }
  .repo-files__file-actions { justify-content:flex-start; }
}
@media (pointer:coarse) {
  .repo-files__tree-root,.repo-files__tree-name,.repo-files__tree-toggle,.repo-files__tree-more,.repo-files__row--item { min-block-size:44px; }
  .repo-files__file-actions .v-btn,.repo-files__refs > .v-btn,.repo-files__actions .v-btn { min-block-size:44px; }
  .repo-files__file-actions .v-btn--icon,.repo-files__refs > .v-btn--icon,.repo-files__actions .v-btn--icon { min-inline-size:44px; }
}
</style>
