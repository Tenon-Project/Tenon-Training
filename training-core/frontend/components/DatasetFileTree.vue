<template>
  <div class="dataset-file-tree">
    <div class="dataset-file-tree__breadcrumb" v-if="breadcrumbParts.length">
      <v-btn variant="text" size="small" density="compact" @click="navigateTo('')">
        <v-icon size="small">mdi-home</v-icon>
      </v-btn>
      <template v-for="(part, i) in breadcrumbParts" :key="i">
        <span class="text-medium-emphasis mx-1">/</span>
        <v-btn
          variant="text"
          size="small"
          density="compact"
          @click="navigateTo(breadcrumbPaths[i])"
        >{{ part }}</v-btn>
      </template>
    </div>

    <div v-if="loading && !items.length" class="text-center py-6 text-body-2 text-medium-emphasis">{{ t('training_core.datasetFileTree.loading', '加载文件列表...') }}</div>
    <v-alert v-if="errorText" type="error" variant="tonal" class="ma-2">
      {{ errorText }}
      <template #append><v-btn size="small" variant="text" @click="retry">{{ t('training_core.common.actions.retry') }}</v-btn></template>
    </v-alert>
    <div v-if="!loading && !errorText && items.length === 0" class="text-center py-6 text-body-2 text-medium-emphasis">
      <StateIllustration name="no-files" :width="132" />
      <p class="mb-2">{{ emptyText }}</p>
      <v-btn
        size="small"
        variant="tonal"
        color="primary"
        prepend-icon="mdi-refresh"
        :loading="loading"
        @click="refresh"
      >{{ t('training_core.common.actions.refresh', '刷新') }}</v-btn>
    </div>
    <v-list v-if="items.length" density="compact" class="dataset-file-tree__list">
      <v-list-item
        v-if="prefix"
        prepend-icon="mdi-folder-arrow-up"
        :title="t('training_core.datasetFileTree.parentDirectory', '上一级')"
        @click="navigateUp"
      />
      <v-list-item
        v-for="item in items"
        :key="item.path"
        :prepend-icon="itemIcon(item)"
        :title="itemLabel(item)"
        :subtitle="itemSubtitle(item)"
        @click="item.type === 'dir' ? navigateTo(item.path + '/') : emit('select-file', item)"
        :class="{ 'cursor-pointer': true, 'dataset-file-tree__item--selected': item.path === selectedPath }"
      />
      <v-list-item v-if="items.length < total" prepend-icon="mdi-chevron-down" :title="t('training_core.datasetFileTree.more', '加载更多')" :disabled="loading" @click="loadMore" />
    </v-list>

    <div v-if="totalFiles > 0" class="dataset-file-tree__summary text-caption text-medium-emphasis">
      {{ t('training_core.datasetFileTree.summary', '{count} 个文件，共 {size}', { count: totalFiles, size: formatSize(totalBytes) }) }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatSize } from '../composables/useFormatting.ts'
import { parseDatasetFiles } from '../utils/datasetFileList.ts'

interface FileItem {
  path: string
  type: 'file' | 'dir'
  size_bytes: number
  blob_hash: string
  mime_type: string
  created_at?: string | null
  is_symlink: boolean
  link_target: string
}

interface FileTreeResponse {
  list?: FileItem[]
  total?: number
  files?: number
  bytes?: number
}

const props = defineProps<{
  projectId: string
  datasetId: string
  versionId: string
  search?: string
  initialPrefix?: string
  initialPath?: string
}>()

const emit = defineEmits<{
  (e: 'select-file', item: FileItem): void
  (e: 'prefix-change', prefix: string): void
  (e: 'files-change', items: FileItem[], total: number): void
  (e: 'load-error', message: string): void
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const items = ref<FileItem[]>([])
const loading = ref(false)
const prefix = ref(props.initialPrefix || '')
const selectedPath = ref(props.initialPath || '')
const page = ref(1)
const total = ref(0)
const totalFiles = ref(0)
const totalBytes = ref(0)
const directoryError = ref('')
const errorText = directoryError
let directorySerial = 0
let summarySerial = 0
let failedPage = 1
let failedSummary = false
watch(errorText, message => emit('load-error', message))

const breadcrumbParts = computed(() => {
  const p = (prefix.value || '').replace(/\/+$/, '')
  return p ? p.split('/') : []
})

const breadcrumbPaths = computed(() => {
  const parts = breadcrumbParts.value
  const paths: string[] = []
  for (let i = 0; i < parts.length; i++) {
    paths.push(parts.slice(0, i + 1).join('/') + '/')
  }
  return paths
})

const emptyText = computed(() =>
  prefix.value
    ? t('training_core.datasetFileTree.empty.currentDir', '当前目录暂无文件')
    : t('training_core.datasetFileTree.empty.root', '暂无文件，或索引仍在后台生成')
)

/** 加载当前目录的文件树。 */
async function load(next = 1, summary = false): Promise<void> {
  const serial = ++directorySerial
  const summaryToken = summary ? ++summarySerial : 0
  const target = [props.projectId, props.datasetId, props.versionId]
  if (!props.projectId || !props.datasetId || !props.versionId) { loading.value = false; return }
  if (next === 1) clearTimeout(searchTimer)
  if (next === 1) {
    items.value = []
    total.value = 0
    page.value = 1
    emit('files-change', [], 0)
  }
  loading.value = true
  directoryError.value = ''
  try {
    const resp = await apiCall<FileTreeResponse>(
      c => c.get<FileTreeResponse>(trainingEndpoints.datasets.versionTree(props.projectId, props.datasetId, props.versionId), {
        params: { prefix: prefix.value, recursive: false, page: next, page_size: 200, summary, search: props.search?.trim() || undefined },
      }),
      { silent: true },
    )
    const rows = parseDatasetFiles(resp)
    if (summary && summaryToken === summarySerial && target.every((id, index) => id === [props.projectId, props.datasetId, props.versionId][index])) {
      totalFiles.value = resp?.files ?? 0
      totalBytes.value = resp?.bytes ?? 0
    }
    if (serial !== directorySerial) return
    const unique = new Map((next === 1 ? [] : items.value).map(item => [item.path, item]))
    for (const row of rows) unique.set(row.path, row)
    items.value = [...unique.values()]
    total.value = resp?.total ?? items.value.length
    page.value = next
    emit('files-change', items.value, total.value)
  } catch {
    if (serial !== directorySerial) return
    failedPage = next
    failedSummary = summary
    directoryError.value = t('training_core.datasetFileTree.errors.loadFailed')
  }
  finally { if (serial === directorySerial) loading.value = false }
}

function refresh(): void {
  void load(1, true)
}

function retry(): void {
  void load(failedPage, failedSummary)
}

function loadMore() {
  if (!loading.value && items.value.length < total.value) void load(page.value + 1)
}

let searchTimer: ReturnType<typeof setTimeout> | undefined
watch(() => props.search, () => {
  ++directorySerial
  clearTimeout(searchTimer)
  loading.value = true
  items.value = []
  total.value = 0
  emit('files-change', [], 0)
  searchTimer = setTimeout(() => void load(), 250)
}, { flush: 'sync' })
defineExpose({ refresh, loadMore })
onBeforeUnmount(() => { ++directorySerial; ++summarySerial; clearTimeout(searchTimer) })

/** 导航到指定目录前缀。 */
function navigateTo(path: string): void {
  prefix.value = path
  selectedPath.value = ''
  emit('prefix-change', prefix.value)
  void load()
}

/** 返回上级目录。 */
function navigateUp(): void {
  const p = prefix.value.replace(/\/+$/, '')
  const parts = p.split('/')
  parts.pop()
  prefix.value = parts.length > 0 ? parts.join('/') + '/' : ''
  selectedPath.value = ''
  emit('prefix-change', prefix.value)
  void load()
}

/** 根据文件扩展名返回列表图标。 */
function itemIcon(item: FileItem): string {
  if (item.type === 'dir') return 'mdi-folder'
  const ext = (item.path.split('.').pop() || '').toLowerCase()
  const map: Record<string, string> = {
    py: 'mdi-language-python', js: 'mdi-language-javascript', ts: 'mdi-language-typescript',
    json: 'mdi-code-json', yaml: 'mdi-file-tree', yml: 'mdi-file-tree',
    md: 'mdi-language-markdown', csv: 'mdi-file-delimited', txt: 'mdi-file-document',
    png: 'mdi-file-image', jpg: 'mdi-file-image', jpeg: 'mdi-file-image', svg: 'mdi-file-image',
    pdf: 'mdi-file-pdf-box', zip: 'mdi-folder-zip', tar: 'mdi-folder-zip', gz: 'mdi-folder-zip',
  }
  return map[ext] || 'mdi-file'
}

/** 提取路径末尾作为展示名。 */
function itemLabel(item: FileItem): string {
  const name = item.path.split('/').pop() || item.path
  return name
}

/** 生成文件或目录的副标题。 */
function itemSubtitle(item: FileItem): string {
  if (item.type === 'dir') return t('training_core.datasetFileTree.item.folder', '文件夹')
  const size = formatSize(item.size_bytes || 0)
  const mime = item.mime_type || ''
  if (isImageFile(item)) return t('training_core.datasetFileTree.item.imagePreview', '{size} · 图片预览: 点击文件', { size })
  return mime ? `${size} · ${mime}` : size
}

/** 判断文件是否为图片类型。 */
function isImageFile(item: FileItem): boolean {
  return item.type === 'file' && (item.mime_type || '').startsWith('image/')
}

watch(() => [props.projectId, props.datasetId, props.versionId], () => {
  ++directorySerial
  ++summarySerial
  loading.value = false
  items.value = []
  totalFiles.value = totalBytes.value = total.value = 0
  directoryError.value = ''
  emit('files-change', [], 0)
  prefix.value = props.initialPrefix || ''
  selectedPath.value = props.initialPath || ''
  if (props.projectId && props.datasetId && props.versionId) {
    refresh()
  }
}, { immediate: true })

watch(() => props.initialPath, (path) => {
  selectedPath.value = path || ''
})

watch(() => props.initialPrefix, (nextPrefix) => {
  const normalized = nextPrefix || ''
  if (normalized === prefix.value) return
  prefix.value = normalized
  selectedPath.value = ''
  if (props.versionId) void load()
})
</script>

<style scoped>
.dataset-file-tree__breadcrumb {
  display: flex;
  align-items: center;
  padding: 8px 12px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  flex-wrap: wrap;
}
.dataset-file-tree__list {
  padding: 4px 0;
}
.dataset-file-tree__summary {
  padding: 10px 14px;
  border-top: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.75));
}
.dataset-file-tree__item--selected {
  background: rgba(var(--v-theme-primary), 0.08);
}
.cursor-pointer {
  cursor: pointer;
}
</style>
