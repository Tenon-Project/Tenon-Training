<template>
  <div class="dataset-resource-preview-panel">
    <div v-if="props.showHeading" class="resource-panel__heading">
      <span>{{ t('training_core.datasetResourceExplorer.sections.preview', '文件详情') }}</span>
      <v-chip v-if="file" size="x-small" variant="tonal" color="primary">
        {{ file.mime_type || t('training_core.datasetResourceExplorer.metadata.unknownMime', 'application/octet-stream') }}
      </v-chip>
    </div>

    <DatasetFileViewer
      v-if="file"
      ref="viewerRef"
      :project-id="projectId"
      :dataset-id="datasetId"
      :version-id="versionId"
      :file-path="file.path"
      :mime-type="file.mime_type"
      :blob-hash="file.blob_hash"
      :size-bytes="file.size_bytes"
    />
    <div v-if="file" class="resource-metadata pa-3">
      <div class="resource-metadata__path">
        <span class="text-caption text-medium-emphasis">{{ t('training_core.datasetResourceExplorer.metadata.path', '路径') }}</span>
        <code>{{ file.path }}</code>
      </div>
      <div class="resource-metadata__grid">
        <span><small>{{ t('training_core.datasetResourceExplorer.metadata.type', 'MIME') }}</small>{{ file.mime_type || t('training_core.common.empty', '-') }}</span>
        <span><small>{{ t('training_core.datasetResourceExplorer.metadata.size', '大小') }}</small>{{ formatSize(file.size_bytes) }}</span>
        <span><small>{{ t('training_core.datasetResourceExplorer.metadata.sha256', 'SHA-256') }}</small><code class="resource-metadata__hash">{{ file.blob_hash || t('training_core.common.empty', '-') }}</code></span>
        <span><small>{{ t('training_core.datasetResourceExplorer.metadata.indexedAt', '索引时间') }}</small>{{ formatTime(file.created_at) }}</span>
        <span><small>{{ t('training_core.datasetResourceExplorer.metadata.symlink', '链接') }}</small>{{ file.is_symlink ? file.link_target || t('training_core.datasetResourceExplorer.metadata.yes', '是') : t('training_core.datasetResourceExplorer.metadata.no', '否') }}</span>
      </div>
    </div>
    <div v-else class="resource-empty resource-empty--preview">
      <v-icon size="48" class="mb-2">mdi-eye-outline</v-icon>
      <div>{{ t('training_core.datasetResourceExplorer.empty.selectFile', '从文件列表选择文件') }}</div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatSize, formatTime } from '../composables/useFormatting.ts'
import DatasetFileViewer from './DatasetFileViewer.vue'

interface PreviewFile {
  path: string
  size_bytes: number
  blob_hash: string
  mime_type: string
  created_at?: string | null
  is_symlink: boolean
  link_target: string
}

interface ViewerExpose {
  canAccessFile: boolean
  doDownload: () => void
  openInNewWindow: () => void
  copyPath: () => Promise<void>
}

const props = withDefaults(defineProps<{
  file: PreviewFile | null
  projectId: string
  datasetId: string
  versionId: string
  showHeading?: boolean
}>(), { showHeading: true })

const { t } = useTrainingI18n()
const viewerRef = ref<ViewerExpose | null>(null)

function doDownload(): void { viewerRef.value?.doDownload() }
function openInNewWindow(): void { viewerRef.value?.openInNewWindow() }
async function copyPath(): Promise<void> {
  if (!viewerRef.value) throw new Error('File viewer unavailable')
  await viewerRef.value.copyPath()
}

const canAccessFile = computed(() => Boolean(viewerRef.value?.canAccessFile))
defineExpose({ doDownload, openInNewWindow, copyPath, canAccessFile })
</script>

<style scoped>
.dataset-resource-preview-panel { min-width: 0; min-height: 100%; }
.resource-panel__heading { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; font-size: 13px; font-weight: 600; border-bottom: 1px solid rgba(var(--v-border-color), .12); }
.resource-empty { display: flex; min-height: 300px; flex-direction: column; align-items: center; justify-content: center; color: rgba(var(--v-theme-on-surface), .58); text-align: center; padding: 24px; }
.resource-empty--preview { min-height: 420px; }
.resource-metadata { border-top: 1px solid rgba(var(--v-border-color), .12); }
.resource-metadata__path { display: flex; gap: 10px; flex-direction: column; margin-bottom: 12px; }
.resource-metadata code { word-break: break-all; font-size: 12px; }
.resource-metadata__hash { color: rgb(var(--v-theme-on-surface)); }
.resource-metadata__grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; font-size: 12px; }
.resource-metadata__grid span { display: flex; flex-direction: column; gap: 2px; min-width: 0; word-break: break-word; }
.resource-metadata small { color: rgba(var(--v-theme-on-surface), .58); }

@media (max-width: 700px) {
  .resource-metadata__grid { grid-template-columns: 1fr; }
  .resource-empty--preview { min-height: 260px; }
}
</style>
