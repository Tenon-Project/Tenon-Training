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

    <div v-if="loading" class="text-center py-6 text-body-2 text-medium-emphasis">{{ t('training_core.datasetFileTree.loading', '加载文件列表...') }}</div>
    <v-alert v-else-if="errorText" type="error" variant="tonal" class="ma-2">
      {{ errorText }}
      <template #append><v-btn size="small" variant="text" @click="refresh">{{ t('training_core.common.actions.retry') }}</v-btn></template>
    </v-alert>
    <div v-else-if="items.length === 0" class="text-center py-6 text-body-2 text-medium-emphasis">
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
    <v-list v-else density="compact" class="dataset-file-tree__list">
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
}

const props = defineProps<{
  projectId: string
  datasetId: string
  versionId: string
  initialPrefix?: string
  initialPath?: string
}>()

const emit = defineEmits<{
  (e: 'select-file', item: FileItem): void
  (e: 'prefix-change', prefix: string): void
  (e: 'files-change', items: FileItem[]): void
  (e: 'load-error', message: string): void
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const items = ref<FileItem[]>([])
const loading = ref(false)
const prefix = ref(props.initialPrefix || '')
const selectedPath = ref(props.initialPath || '')
const allFiles = ref<FileItem[]>([])
const directoryError = ref('')
const indexError = ref('')
const errorText = computed(() => directoryError.value || indexError.value)
let directorySerial = 0
let indexSerial = 0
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

const totalFiles = computed(() => allFiles.value.filter(f => f.type === 'file').length)
const totalBytes = computed(() => allFiles.value.filter(f => f.type === 'file').reduce((s, f) => s + (f.size_bytes || 0), 0))
const emptyText = computed(() =>
  prefix.value
    ? t('training_core.datasetFileTree.empty.currentDir', '当前目录暂无文件')
    : t('training_core.datasetFileTree.empty.root', '暂无文件，或索引仍在后台生成')
)

/** 加载当前目录的文件树。 */
async function load(): Promise<void> {
  const serial = ++directorySerial
  if (!props.projectId || !props.datasetId || !props.versionId) return
  loading.value = true
  directoryError.value = ''
  try {
    const resp = await apiCall<FileTreeResponse>(
      c => c.get<FileTreeResponse>(trainingEndpoints.datasets.versionTree(props.projectId, props.datasetId, props.versionId), {
        params: { prefix: prefix.value, recursive: false },
      }),
      { silent: true },
    )
    if (serial !== directorySerial) return
    items.value = parseDatasetFiles(resp)
  } catch {
    if (serial !== directorySerial) return
    items.value = []
    directoryError.value = t('training_core.datasetFileTree.errors.loadFailed')
  }
  finally { if (serial === directorySerial) loading.value = false }
}

/** 加载全量文件用于统计数量和大小。 */
async function loadAllFiles(): Promise<void> {
  const serial = ++indexSerial
  if (!props.projectId || !props.datasetId || !props.versionId) return
  indexError.value = ''
  try {
    const resp = await apiCall<FileTreeResponse>(
      c => c.get<FileTreeResponse>(trainingEndpoints.datasets.versionTree(props.projectId, props.datasetId, props.versionId), {
        params: { prefix: '', recursive: true },
      }),
      { silent: true },
    )
    if (serial !== indexSerial) return
    allFiles.value = parseDatasetFiles(resp)
  } catch {
    if (serial !== indexSerial) return
    allFiles.value = []
    indexError.value = t('training_core.datasetFileTree.errors.loadFailed')
  } finally {
    if (serial === indexSerial) emit('files-change', allFiles.value)
  }
}

/** 手动刷新当前目录和文件统计。 */
function refresh(): void {
  void load()
  void loadAllFiles()
}

defineExpose({ refresh })
onBeforeUnmount(() => { ++directorySerial; ++indexSerial })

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
  ++indexSerial
  loading.value = false
  items.value = []
  allFiles.value = []
  directoryError.value = ''
  indexError.value = ''
  emit('files-change', [])
  prefix.value = props.initialPrefix || ''
  selectedPath.value = props.initialPath || ''
  if (props.projectId && props.datasetId && props.versionId) {
    void load()
    void loadAllFiles()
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
