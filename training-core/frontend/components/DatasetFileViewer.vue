<template>
  <div class="dataset-file-viewer">
    <div class="dataset-file-viewer__header">
      <v-icon size="small" class="me-2">{{ fileIcon }}</v-icon>
      <span class="dataset-file-viewer__name text-body-2 font-weight-medium">{{ fileName }}</span>
      <span class="dataset-file-viewer__size text-caption text-medium-emphasis ms-2">{{ formatSize(fileSize) }}</span>
      <v-spacer />
      <div
        v-if="textContent !== null && hasRichMode"
        class="dataset-file-viewer__mode me-2"
        role="group"
      >
        <button
          type="button"
          class="dataset-file-viewer__mode-btn"
          :class="{ 'is-active': textViewMode === 'rendered' }"
          @click="textViewMode = 'rendered'"
        >{{ richModeLabel }}</button>
        <button
          type="button"
          class="dataset-file-viewer__mode-btn"
          :class="{ 'is-active': textViewMode === 'raw' }"
          @click="textViewMode = 'raw'"
        >{{ t('training_core.datasetFileViewer.modes.raw', '源码') }}</button>
      </div>
      <v-btn
        v-if="textContent !== null"
        icon
        size="small"
        variant="text"
        :title="textCopied ? t('training_core.common.actions.copied', '已复制') : t('training_core.datasetFileViewer.actions.copyContent', '复制内容')"
        @click="copyTextContent"
      ><v-icon>{{ textCopied ? 'mdi-check' : 'mdi-content-copy' }}</v-icon></v-btn>
      <v-btn
        v-if="objectUrl"
        icon
        size="small"
        variant="text"
        @click="doDownload"
        :title="t('training_core.datasetFileViewer.actions.download', '下载')"
      ><v-icon>mdi-download</v-icon></v-btn>
    </div>

    <div v-if="loading" class="text-center py-8 text-body-2 text-medium-emphasis">{{ t('training_core.datasetFileViewer.loading', '加载文件内容...') }}</div>
    <div v-else-if="error" class="pa-4">
      <v-alert type="warning" density="compact" variant="tonal">
        {{ error }}
        <template #append><v-btn variant="text" size="small" @click="load">{{ t('training_core.common.actions.retry') }}</v-btn></template>
      </v-alert>
    </div>
    <div v-else-if="isImage" class="dataset-file-viewer__image">
      <img :src="objectUrl" :alt="fileName" @error="onImageError" />
    </div>
    <div v-else-if="textContent !== null" class="dataset-file-viewer__content">
      <p v-if="textTruncated" class="px-4 py-2 text-caption text-medium-emphasis dataset-file-viewer__truncated">{{ t('training_core.datasetFileViewer.textTruncated', '仅预览前 256 KiB，下载可查看完整文件') }}</p>
      <div v-if="isMarkdown && textViewMode === 'rendered'" class="pa-4">
        <DatasetCardMarkdown :source="textContent" :show-header="false" />
      </div>
      <DatasetTabularPreview
        v-else-if="tabularPreview && textViewMode === 'rendered'"
        :preview="tabularPreview"
      />
      <pre v-show="!hasRichMode || textViewMode === 'raw'" class="dataset-file-viewer__pre"><code>{{ textContent }}</code></pre>
    </div>
    <div v-else class="pa-4 text-center">
      <v-icon size="48" class="text-medium-emphasis mb-2">mdi-file-question-outline</v-icon>
      <p class="text-body-2 text-medium-emphasis">{{ t('training_core.datasetFileViewer.binaryUnavailable', '无法预览此文件（二进制格式）') }}</p>
      <v-btn v-if="objectUrl" color="primary" variant="tonal" prepend-icon="mdi-download" @click="doDownload">
        {{ t('training_core.datasetFileViewer.actions.downloadFile', '下载文件') }}
      </v-btn>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatSize } from '../composables/useFormatting.ts'
import DatasetCardMarkdown from './DatasetCardMarkdown.vue'
import DatasetTabularPreview from './DatasetTabularPreview.vue'
import { detectTabularKind, parseDatasetTabularPreview } from '../utils/datasetTabular.ts'
import { presentDatasetFile } from '../utils/datasetFileIcons.ts'

const props = defineProps<{
  projectId: string
  datasetId: string
  versionId: string
  filePath: string
  mimeType?: string
  blobHash?: string
  sizeBytes?: number
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const S3_PROXY_PREFIX = '/s3'
const S3_SIGNED_HOST_HEADER = 'X-S3-Presigned-Host'

const loading = ref(false)
const error = ref('')
const textContent = ref<string | null>(null)
const textTruncated = ref(false)
const textViewMode = ref<'rendered' | 'raw'>('rendered')
const textCopied = ref(false)
let copyTimer: ReturnType<typeof setTimeout> | null = null
const TEXT_PREVIEW_MAX_BYTES = 256 * 1024
const fileBlob = ref<Blob | null>(null)
const objectUrl = ref('')
const fileSize = ref(Number(props.sizeBytes || 0))
let loadSerial = 0
let previewWindowUrl = ''

const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'bmp', 'ico'])
const TEXT_EXTS = new Set([
  'py', 'js', 'ts', 'tsx', 'jsx', 'json', 'jsonl', 'ndjson', 'yaml', 'yml', 'toml', 'ini', 'cfg',
  'md', 'markdown', 'rst', 'txt', 'log', 'csv', 'tsv', 'xml', 'html', 'css', 'scss',
  'sh', 'bash', 'zsh', 'fish', 'sql', 'r', 'jl', 'go', 'rs', 'java', 'c',
  'cpp', 'h', 'hpp', 'rb', 'php', 'pl', 'lua', 'scala', 'kt', 'swift',
  'dockerfile', 'makefile', 'gitignore', 'env', 'properties', 'conf',
])

interface PresignedFileMeta {
  mode: 'presigned'
  presigned_url: string
  size_bytes: number
  mime_type: string
  reason: string
}

interface S3Target {
  url: string
  headers: Record<string, string>
}

interface ErrorResponseShape {
  status?: unknown
  data?: unknown
}

const fileExt = computed(() => {
  const parts = props.filePath.split('.')
  return parts.length > 1 ? parts.pop()!.toLowerCase() : ''
})

const fileName = computed(() => props.filePath.split('/').pop() || props.filePath)

const isImage = computed(() => IMAGE_EXTS.has(fileExt.value) || (props.mimeType || '').startsWith('image/'))
const isMarkdown = computed(() => fileExt.value === 'md' || fileExt.value === 'markdown' || (props.mimeType || '').includes('markdown'))
const tabularKind = computed(() => detectTabularKind(props.filePath, props.mimeType || ''))
const tabularPreview = computed(() => {
  if (!tabularKind.value || textContent.value === null) return null
  return parseDatasetTabularPreview(textContent.value, tabularKind.value)
})
const hasRichMode = computed(() => Boolean(isMarkdown.value || tabularPreview.value))
const richModeLabel = computed(() => isMarkdown.value
  ? t('training_core.datasetFileViewer.modes.preview', '预览')
  : t('training_core.datasetFileViewer.modes.table', '表格'))

const fileIcon = computed(() => presentDatasetFile(props.filePath, props.mimeType || '', false).icon)

/** 加载文件元数据并通过预签名 URL 下载可预览内容。 */
async function load(): Promise<void> {
  const serial = ++loadSerial
  loading.value = true
  error.value = ''
  textContent.value = null
  textTruncated.value = false
  fileBlob.value = null
  fileSize.value = Number(props.sizeBytes || 0)
  revokeObjectUrl()
  if (!props.projectId || !props.datasetId || !props.versionId || !props.filePath) {
    loading.value = false
    return
  }

  try {
    const meta = await fetchPresignedFileMeta()
    if (serial !== loadSerial) return

    fileSize.value = Number(meta.size_bytes || props.sizeBytes || 0)
    const blob = await downloadBlobWithRefresh(meta, fetchPresignedFileMeta)
    if (serial !== loadSerial) return
    fileBlob.value = blob
    objectUrl.value = URL.createObjectURL(blob)
    const ct = (meta.mime_type || props.mimeType || blob.type || '').toLowerCase()

    if (isImage.value) {
      return
    } else if (TEXT_EXTS.has(fileExt.value) || ct.startsWith('text/') || ct.includes('json') || ct.includes('xml')) {
      const text = new TextDecoder().decode(await blob.slice(0, TEXT_PREVIEW_MAX_BYTES).arrayBuffer(), { stream: true })
      if (serial === loadSerial) {
        textContent.value = text
        textTruncated.value = blob.size > TEXT_PREVIEW_MAX_BYTES
      }
    }
  } catch (err: unknown) {
    if (serial === loadSerial) error.value = extractLoadError(err)
  } finally {
    if (serial === loadSerial) loading.value = false
  }
}

/** 获取后端签发的 S3存储 预签名下载元数据。 */
async function fetchPresignedFileMeta(): Promise<PresignedFileMeta> {
  const meta = await apiCall<unknown>(
    c => c.get<unknown>(trainingEndpoints.datasets.versionFile(props.projectId, props.datasetId, props.versionId, encodePathSegments(props.filePath))),
    { silent: true },
  )
  return normalizePresignedFileMeta(meta)
}

/** 使用浏览器 object URL 触发文件下载。 */
function doDownload(): void {
  if (!objectUrl.value) return
  const a = document.createElement('a')
  a.href = objectUrl.value
  a.download = fileName.value
  a.click()
}

function openInNewWindow(): void {
  if (!objectUrl.value || !fileBlob.value) return
  if (fileBlob.value.type === 'application/pdf') {
    window.open(objectUrl.value, '_blank', 'noopener,noreferrer')
    return
  }
  const content = isImage.value
    ? `<img src="${escapePreviewText(objectUrl.value)}" alt="${escapePreviewText(fileName.value)}">`
    : textContent.value !== null
      ? `<pre>${escapePreviewText(textContent.value)}</pre>`
      : `<p>${escapePreviewText(t('training_core.datasetFileViewer.binaryUnavailable', '无法预览此文件（二进制格式）'))}</p>`
  const policy = "default-src 'none'; img-src blob:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
  const markup = `<html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${policy}"><title>${escapePreviewText(fileName.value)}</title><style>:root{color-scheme:light dark}body{margin:16px}img{max-width:100%;height:auto}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style></head><body>${content}</body></html>`
  if (previewWindowUrl) URL.revokeObjectURL(previewWindowUrl)
  previewWindowUrl = URL.createObjectURL(new Blob([markup], { type: 'text/html' }))
  window.open(previewWindowUrl, '_blank', 'noopener,noreferrer')
}

function escapePreviewText(value: string): string {
  return value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;')
}

async function copyPath(): Promise<void> {
  if (!props.filePath || !navigator.clipboard) throw new Error('Clipboard unavailable')
  await navigator.clipboard.writeText(props.filePath)
}

async function copyTextContent(): Promise<void> {
  if (!textContent.value || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(textContent.value)
    textCopied.value = true
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { textCopied.value = false }, 1800)
  } catch { /* ignore clipboard errors */ }
}

/** 图片加载失败时展示可诊断错误。 */
function onImageError(): void {
  error.value = t('training_core.datasetFileViewer.errors.imageLoadFailed', '图片加载失败')
}

/** 对路径的每段分别编码，避免斜杠被编码后破坏后端路由。 */
function encodePathSegments(value: string): string {
  return String(value || '')
    .split('/')
    .map(part => encodeURIComponent(part))
    .join('/')
}

/** 将后端 unavailable reason 映射为用户可读文案。 */
function unavailableReason(reason: string): string {
  if (reason === 'file_too_large_or_unindexed') return t('training_core.datasetFileViewer.errors.tooLargeOrUnindexed', '文件过大或尚未索引，无法在线预览')
  if (reason === 'unavailable') return t('training_core.datasetFileViewer.errors.unavailable', '文件内容不可用')
  if (reason === 'plugin_unavailable') return t('training_core.datasetFileViewer.errors.pluginUnavailable', '存储服务暂不可用')
  return t('training_core.datasetFileViewer.errors.notFound', '文件未找到或不可用')
}

/** 从 HTTP/S3存储 异常中提取可展示错误。 */
function extractLoadError(err: unknown): string {
  const response = extractErrorResponse(err)
  const status = Number(response?.status || 0)
  const data: Record<string, unknown> = isRecord(response?.data) ? response.data : {}
  const reason = readString(data.reason)
  if (status === 404) return unavailableReason(reason)
  if (status === 403) return t('training_core.datasetFileViewer.errors.forbidden', '没有权限访问此文件')
  const message = trainingApiErrorMessage(err, '')
  if (/S3 HTTP 403/i.test(message)) return t('training_core.datasetFileViewer.errors.s3Forbidden')
  if (/S3 HTTP 404/i.test(message)) return t('training_core.datasetFileViewer.errors.s3NotFound')
  if (/^S3 HTTP /i.test(message)) return t('training_core.datasetFileViewer.errors.loadFailed')
  return message || t('training_core.datasetFileViewer.errors.loadFailed', '加载文件失败')
}

/** 将 S3存储 预签名 URL 转换为当前面板可访问的反向代理 URL。 */
function resolvePresignedS3Target(rawUrl: string): S3Target {
  if (!/^https?:\/\//i.test(rawUrl)) return { url: rawUrl, headers: {} }
  try {
    const parsed = new URL(rawUrl)
    const pathAndQuery = `${parsed.pathname}${parsed.search}`
    if (parsed.pathname.startsWith(`${S3_PROXY_PREFIX}/`)) {
      return {
        url: pathAndQuery,
        headers: { [S3_SIGNED_HOST_HEADER]: parsed.host },
      }
    }
    return {
      url: `${S3_PROXY_PREFIX}${pathAndQuery}`,
      headers: { [S3_SIGNED_HOST_HEADER]: parsed.host },
    }
  } catch {
    return { url: rawUrl, headers: {} }
  }
}

async function downloadBlobWithRefresh(
  initialMeta: PresignedFileMeta,
  refreshMeta: () => Promise<PresignedFileMeta>,
  attempts = 2,
): Promise<Blob> {
  let meta = initialMeta
  let lastError: unknown = null
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      const target = resolvePresignedS3Target(meta.presigned_url)
      return await downloadBlobFromS3(target.url, target.headers)
    } catch (err) {
      lastError = err
      if (attempt < attempts && shouldRefreshPresignedUrl(err)) {
        meta = await refreshMeta()
        continue
      }
      throw err
    }
  }
  throw lastError instanceof Error ? lastError : new Error(t('training_core.datasetFileViewer.errors.loadFailed', '加载文件失败'))
}

/** 通过 XHR 下载 blob，使自定义 S3存储 签名 Host header 可控。 */
function downloadBlobFromS3(url: string, headers: Record<string, string>): Promise<Blob> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('GET', url, true)
    xhr.responseType = 'blob'
    Object.entries(headers).forEach(([name, value]) => xhr.setRequestHeader(name, value))
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(xhr.response)
      } else {
        reject(new Error(`S3 HTTP ${xhr.status}`))
      }
    }
    xhr.onerror = () => reject(new Error(t('training_core.datasetFileViewer.errors.s3RequestFailed')))
    xhr.send()
  })
}

/** 判断 S3存储 下载错误是否值得刷新预签名 URL 后重试。 */
function shouldRefreshPresignedUrl(err: unknown): boolean {
  const message = err instanceof Error ? err.message : isRecord(err) ? readString(err.message) : ''
  return /S3 HTTP (401|403|408|429|5\d\d)/i.test(message) || message === t('training_core.datasetFileViewer.errors.s3RequestFailed')
}

/** 释放 object URL，避免切换文件或卸载组件后泄漏浏览器内存。 */
function revokeObjectUrl(): void {
  if (previewWindowUrl) URL.revokeObjectURL(previewWindowUrl)
  previewWindowUrl = ''
  if (objectUrl.value) URL.revokeObjectURL(objectUrl.value)
  objectUrl.value = ''
}

/** 判断未知值是否为普通对象。 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

/** 将未知值安全转换为字符串。 */
function readString(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

/** 将未知值安全转换为非负数字。 */
function readNonNegativeNumber(value: unknown): number {
  const parsed = Number(value ?? 0)
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0
}

/** 解析预签名文件元数据，拒绝不完整响应。 */
function normalizePresignedFileMeta(value: unknown): PresignedFileMeta {
  if (!isRecord(value) || value.mode !== 'presigned' || !value.presigned_url) {
    const reason = isRecord(value) ? readString(value.reason) : ''
    throw new Error(unavailableReason(reason))
  }
  return {
    mode: 'presigned',
    presigned_url: readString(value.presigned_url),
    size_bytes: readNonNegativeNumber(value.size_bytes),
    mime_type: readString(value.mime_type),
    reason: readString(value.reason),
  }
}

/** 提取类 HTTP 客户端错误对象中的 response 字段。 */
function extractErrorResponse(err: unknown): ErrorResponseShape | null {
  if (!isRecord(err) || !isRecord(err.response)) return null
  return err.response
}

watch(() => [props.projectId, props.datasetId, props.versionId, props.filePath], () => {
  textViewMode.value = 'rendered'
  void load()
}, { immediate: true })

onBeforeUnmount(() => {
  ++loadSerial
  if (copyTimer) clearTimeout(copyTimer)
  revokeObjectUrl()
})

const canAccessFile = computed(() => Boolean(objectUrl.value) && !loading.value && !error.value)
defineExpose({ doDownload, openInNewWindow, copyPath, canAccessFile })
</script>

<style scoped>
.dataset-file-viewer__header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  padding: 8px 12px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: rgba(var(--v-theme-surface-variant), 0.16);
}
.dataset-file-viewer__mode {
  display: inline-flex;
  align-items: center;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.2));
  border-radius: 6px;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
}
.dataset-file-viewer__mode-btn {
  border: 0;
  padding: 2px 10px;
  height: 24px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.dataset-file-viewer__mode-btn + .dataset-file-viewer__mode-btn {
  border-left: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
}
.dataset-file-viewer__mode-btn.is-active {
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}
.dataset-file-viewer__truncated {
  margin: 0;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
  background: rgba(var(--v-theme-warning), 0.08);
}
.dataset-file-viewer__image {
  display: flex;
  justify-content: center;
  padding: 16px;
}
.dataset-file-viewer__name { min-width: 0; overflow-wrap: anywhere; }
.dataset-file-viewer__size { flex-shrink: 0; white-space: nowrap; }
.dataset-file-viewer__image img {
  max-width: 100%;
  max-height: 500px;
  object-fit: contain;
  border-radius: 4px;
}
.dataset-file-viewer__content {
  max-height: 600px;
  overflow: auto;
}
.dataset-file-viewer__pre {
  margin: 0;
  padding: 12px 16px;
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 13px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
  background: rgba(var(--v-theme-surface-variant), 0.15);
}
</style>
