<template>
  <div class="dataset-file-viewer" :class="{ 'dataset-file-viewer--embedded': embeddedBrowser }">
    <div v-if="!embeddedBrowser || (textContent !== null && hasRichMode)" class="dataset-file-viewer__header">
      <template v-if="!embeddedBrowser">
        <v-icon size="small" class="me-2">{{ fileIcon }}</v-icon>
        <span class="dataset-file-viewer__name text-body-2 font-weight-medium">{{ fileName }}</span>
        <span class="dataset-file-viewer__size text-caption text-medium-emphasis ms-2">{{ formatSize(fileSize) }}</span>
        <v-spacer />
      </template>
      <div
        v-if="textContent !== null && hasRichMode"
        class="dataset-file-viewer__mode me-2"
        role="group"
      >
        <button
          type="button"
          class="dataset-file-viewer__mode-btn"
          :class="{ 'is-active': textViewMode === 'rendered' }"
          :aria-pressed="textViewMode === 'rendered'"
          @click="setTextViewMode('rendered')"
        >{{ richModeLabel }}</button>
        <button
          type="button"
          class="dataset-file-viewer__mode-btn"
          :class="{ 'is-active': textViewMode === 'raw' }"
          :aria-pressed="textViewMode === 'raw'"
          @click="setTextViewMode('raw')"
        >{{ t('training_core.datasetFileViewer.modes.raw', '源码') }}</button>
      </div>
      <v-spacer v-if="embeddedBrowser" />
      <v-btn
        v-if="!embeddedBrowser && canCopyContent"
        icon
        size="small"
        variant="text"
        :aria-label="t('training_core.datasetFileViewer.actions.copyContent', '复制内容')"
        :title="t('training_core.datasetFileViewer.actions.copyContent', '复制内容')"
        @click="copyTextContent"
      ><v-icon>{{ textCopied ? 'mdi-check' : 'mdi-content-copy' }}</v-icon></v-btn>
      <span v-if="!embeddedBrowser" class="dataset-file-viewer__copy-feedback text-caption" role="status">{{ copyFeedback }}</span>
      <v-btn
        v-if="objectUrl && !embeddedBrowser"
        icon
        size="small"
        variant="text"
        @click="doDownload"
        :aria-label="t('training_core.datasetFileViewer.actions.download', '下载')"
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
    <div v-else-if="(isAudio || isVideo) && !mediaLoadFailed" class="dataset-file-viewer__media">
      <audio v-if="isAudio" :src="objectUrl" controls preload="metadata" :aria-label="fileName" @error="onMediaError" />
      <video v-else :src="objectUrl" controls preload="metadata" playsinline :aria-label="fileName" @error="onMediaError" />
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
      <div v-show="!hasRichMode || textViewMode === 'raw'" class="dataset-file-viewer__source">
        <p v-if="sourceRowsTruncated" class="px-4 py-2 text-caption text-medium-emphasis dataset-file-viewer__truncated">{{ t('training_core.datasetFileViewer.sourceRowsTruncated', '仅展示前 8000 行；下载可查看完整文件') }}</p>
        <pre tabindex="0" role="region" :aria-label="fileName" class="dataset-file-viewer__pre"><code><template v-for="(row, index) in sourceRows" :key="index"><span class="dataset-file-viewer__line" :data-line="index + 1"><span v-for="(token, tokenIndex) in row" :key="tokenIndex" :class="token.kind ? 'dataset-file-viewer__token--' + token.kind : undefined">{{ token.text }}</span></span>{{ index < sourceRows.length - 1 ? '\n' : '' }}</template></code></pre>
      </div>
    </div>
    <div v-else class="pa-4 text-center">
      <v-icon size="48" class="text-medium-emphasis mb-2">mdi-file-question-outline</v-icon>
      <p class="text-body-2 text-medium-emphasis">{{ mediaLoadFailed ? t('training_core.datasetFileViewer.errors.loadFailed', '加载文件失败') : t('training_core.datasetFileViewer.binaryUnavailable', '无法预览此文件（二进制格式）') }}</p>
      <v-btn v-if="objectUrl && !embeddedBrowser" color="primary" variant="tonal" prepend-icon="mdi-download" @click="doDownload">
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
import { proxyPresignedTarget } from '../composables/s3PresignedProxy.ts'

const props = defineProps<{
  projectId: string
  datasetId: string
  versionId: string
  filePath: string
  mimeType?: string
  blobHash?: string
  sizeBytes?: number
  embeddedBrowser?: boolean
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const error = ref('')
const textContent = ref<string | null>(null)
const fullEditableText = ref<string | null>(null)
const textTruncated = ref(false)
const textViewMode = ref<'rendered' | 'raw'>('rendered')
const textCopied = ref(false)
const copyFeedback = ref('')
let copyTimer: ReturnType<typeof setTimeout> | null = null
const TEXT_PREVIEW_MAX_BYTES = 256 * 1024
const TEXT_EDIT_MAX_BYTES = 1024 * 1024
const fileBlob = ref<Blob | null>(null)
const objectUrl = ref('')
const loadedMime = ref('')
const mediaLoadFailed = ref(false)
const fileSize = ref(Number(props.sizeBytes || 0))
let loadSerial = 0
let previewWindowUrl = ''

const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'bmp', 'ico'])
const AUDIO_EXTS = new Set(['mp3', 'wav', 'ogg', 'oga', 'm4a', 'aac', 'flac', 'opus'])
const VIDEO_EXTS = new Set(['mp4', 'webm', 'mov', 'm4v', 'ogv'])
const TEXT_EXTS = new Set([
  'py', 'js', 'ts', 'tsx', 'jsx', 'json', 'jsonl', 'ndjson', 'yaml', 'yml', 'toml', 'ini', 'cfg',
  'md', 'markdown', 'rst', 'txt', 'log', 'csv', 'tsv', 'xml', 'html', 'css', 'scss',
  'sh', 'bash', 'zsh', 'fish', 'sql', 'r', 'jl', 'go', 'rs', 'java', 'c',
  'cpp', 'h', 'hpp', 'rb', 'php', 'pl', 'lua', 'scala', 'kt', 'swift',
  'dockerfile', 'makefile', 'gitignore', 'env', 'properties', 'conf', 'diff', 'patch', 'srt', 'vtt',
])

interface PresignedFileMeta {
  mode: 'presigned'
  presigned_url: string
  size_bytes: number
  mime_type: string
  reason: string
}

interface ErrorResponseShape {
  status?: unknown
  data?: unknown
}

const fileExt = computed(() => {
  const name = props.filePath.split('/').pop() || ''
  const parts = name.split('.')
  return parts.length > 1 ? parts.pop()!.toLowerCase() : (TEXT_EXTS.has(name.toLowerCase()) ? name.toLowerCase() : '')
})

const fileName = computed(() => props.filePath.split('/').pop() || props.filePath)

const mime = computed(() => loadedMime.value || (props.mimeType || '').toLowerCase())
const isImage = computed(() => IMAGE_EXTS.has(fileExt.value) || mime.value.startsWith('image/'))
const isVideo = computed(() => VIDEO_EXTS.has(fileExt.value) || mime.value.startsWith('video/'))
const isAudio = computed(() => !isVideo.value && (AUDIO_EXTS.has(fileExt.value) || mime.value.startsWith('audio/')))
const isMarkdown = computed(() => fileExt.value === 'md' || fileExt.value === 'markdown' || mime.value.includes('markdown'))
const tabularKind = computed(() => detectTabularKind(props.filePath, mime.value))
const tabularPreview = computed(() => {
  if (!tabularKind.value || textContent.value === null) return null
  return parseDatasetTabularPreview(textContent.value, tabularKind.value)
})
const hasRichMode = computed(() => Boolean(isMarkdown.value || tabularPreview.value))
const richModeLabel = computed(() => isMarkdown.value
  ? t('training_core.datasetFileViewer.modes.preview', '预览')
  : t('training_core.datasetFileViewer.modes.table', '表格'))

const fileIcon = computed(() => presentDatasetFile(props.filePath, mime.value, false).icon)
const editableText = computed(() => !loading.value && !error.value ? fullEditableText.value : null)
const canEditText = computed(() => editableText.value !== null)
const canCopyContent = computed(() => !loading.value && !error.value && textContent.value !== null)
const MAX_SOURCE_ROWS = 8000
const HIGHLIGHT_EXTS = new Set([...TEXT_EXTS].filter(ext => !['txt', 'log', 'csv', 'tsv', 'rst', 'md', 'markdown'].includes(ext)))
const KEYWORDS = new Set('abstract as async await break case catch class const continue def delete do else elif enum export extends false finally for foreach from func function if implements import in instanceof interface let new nil None null package pass private protected public raise return self static struct super switch this throw true try type typeof undefined use var void while with yield False True SELECT FROM WHERE JOIN INSERT UPDATE DELETE INTO CREATE TABLE VALUES AS AND OR NOT GROUP BY ORDER LIMIT'.split(' '))
type SourceToken = { text: string; kind?: 'string' | 'comment' | 'number' | 'keyword' | 'key' }

const sourceLines = computed(() => (textContent.value ?? '').split(/\r\n|\r|\n/))
const sourceRowsTruncated = computed(() => sourceLines.value.length > MAX_SOURCE_ROWS)
const sourceRows = computed(() => {
  const lines = sourceLines.value.slice(0, MAX_SOURCE_ROWS)
  const highlight = HIGHLIGHT_EXTS.has(fileExt.value) && (textContent.value?.length || 0) <= 100 * 1024
  return lines.map(line => highlight && line.length <= 4096 ? tokenizeSourceLine(line) : [{ text: line } as SourceToken])
})

function tokenizeSourceLine(line: string): SourceToken[] {
  const matches = /"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`|\/\/.*$|#.*$|--.*$|\b(?:0x[\da-fA-F]+|\d+(?:\.\d+)?(?:e[+-]?\d+)?)\b|\b[A-Za-z_][\w]*\b/g
  const result: SourceToken[] = []
  let end = 0
  const append = (text: string, kind?: SourceToken['kind']) => {
    if (!text) return
    const previous = result[result.length - 1]
    if (previous && previous.kind === kind) previous.text += text
    else result.push({ text, kind })
  }
  for (const match of line.matchAll(matches)) {
    const index = match.index
    const text = match[0]
    append(line.slice(end, index))
    let kind: SourceToken['kind']
    if (/^(?:#|\/\/|--)/.test(text)) kind = 'comment'
    else if (/^["'`]/.test(text)) kind = 'string'
    else if (/^\d/.test(text)) kind = 'number'
    else if (KEYWORDS.has(text)) kind = 'keyword'
    else if (/^\s*:/.test(line.slice(index + text.length))) kind = 'key'
    append(text, kind)
    end = index + text.length
  }
  append(line.slice(end))
  return result
}

function setTextViewMode(mode: 'rendered' | 'raw'): void {
  textViewMode.value = mode
}

/** 加载文件元数据并通过预签名 URL 下载可预览内容。 */
async function load(): Promise<void> {
  const serial = ++loadSerial
  loading.value = true
  error.value = ''
  textContent.value = null
  fullEditableText.value = null
  textTruncated.value = false
  loadedMime.value = ''
  mediaLoadFailed.value = false
  textCopied.value = false
  copyFeedback.value = ''
  if (copyTimer) clearTimeout(copyTimer)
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
    loadedMime.value = ct

    if (isImage.value || isAudio.value || isVideo.value) return
    if (TEXT_EXTS.has(fileExt.value) || ct.startsWith('text/') || ct.includes('json') || ct.includes('xml') || (!fileExt.value && ct === 'application/octet-stream')) {
      const truncated = blob.size > TEXT_PREVIEW_MAX_BYTES
      const withinEditLimit = blob.size <= TEXT_EDIT_MAX_BYTES
      const bytes = await blob.slice(0, withinEditLimit ? TEXT_EDIT_MAX_BYTES : TEXT_PREVIEW_MAX_BYTES).arrayBuffer()
      if (serial !== loadSerial) return
      try {
        const controls = /[\u0000-\u0008\u000b\u000e-\u001f\u007f-\u009f]/
        const full = withinEditLimit
          ? new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
          : null
        if (full !== null && controls.test(full)) return
        const preview = truncated
          ? new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes.slice(0, TEXT_PREVIEW_MAX_BYTES), { stream: true })
          : full
        if (preview === null || controls.test(preview)) return
        textContent.value = preview
        fullEditableText.value = full
        textTruncated.value = truncated
      } catch {
        // Keep the downloadable binary fallback for malformed UTF-8.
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

async function copyTextContent(): Promise<boolean> {
  if (!canCopyContent.value || textContent.value === null) return false
  const serial = loadSerial
  try {
    await navigator.clipboard.writeText(textContent.value)
    if (serial !== loadSerial) return false
    textCopied.value = true
    copyFeedback.value = t('training_core.common.actions.copied', '已复制')
  } catch {
    if (serial !== loadSerial) return false
    textCopied.value = false
    copyFeedback.value = t('training_core.credField.actions.copyFailed', '复制失败')
  }
  if (copyTimer) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => { textCopied.value = false; copyFeedback.value = '' }, 1800)
  return textCopied.value
}

/** 图片加载失败时展示可诊断错误。 */
function onImageError(): void {
  error.value = t('training_core.datasetFileViewer.errors.imageLoadFailed', '图片加载失败')
}

function onMediaError(): void {
  mediaLoadFailed.value = true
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

async function downloadBlobWithRefresh(
  initialMeta: PresignedFileMeta,
  refreshMeta: () => Promise<PresignedFileMeta>,
  attempts = 2,
): Promise<Blob> {
  let meta = initialMeta
  let lastError: unknown = null
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      const target = proxyPresignedTarget(meta.presigned_url)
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
defineExpose({ doDownload, openInNewWindow, copyPath, canAccessFile, editableText, canEditText, textViewMode, setTextViewMode, copyTextContent, canCopyContent })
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
  min-height: 28px;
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
  min-width: 0;
  max-height: 600px;
  overflow: auto;
}
.dataset-file-viewer--embedded .dataset-file-viewer__header {
  padding: 4px 10px;
  background: transparent;
}
.dataset-file-viewer--embedded .dataset-file-viewer__content {
  max-height: min(680px, 72vh);
}
.dataset-file-viewer__media {
  display: flex;
  justify-content: center;
  padding: 16px;
}
.dataset-file-viewer__media audio { width: min(100%, 560px); }
.dataset-file-viewer__media video {
  width: 100%;
  max-height: 520px;
  object-fit: contain;
  background: rgb(var(--v-theme-surface-variant));
}
.dataset-file-viewer__copy-feedback {
  color: rgb(var(--v-theme-on-surface));
}
.dataset-file-viewer__copy-feedback:empty { width: 0; }

.dataset-file-viewer__pre {
  margin: 0;
  padding: 12px 0;
  min-width: max-content;
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 13px;
  line-height: 1.65;
  white-space: pre;
  tab-size: 4;
  background: rgb(var(--v-theme-surface));
}
.dataset-file-viewer__pre:focus-visible, .dataset-file-viewer__mode-btn:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
}
.dataset-file-viewer__line::before {
  content: attr(data-line);
  display: inline-block;
  min-width: 4ch;
  margin-inline-end: 16px;
  padding-inline: 8px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  text-align: end;
  user-select: none;
  border-inline-end: 1px solid rgba(var(--v-border-color), 0.14);
}
.dataset-file-viewer__line { padding-inline-end: 16px; }
.dataset-file-viewer__token--comment { color: rgba(var(--v-theme-on-surface), 0.58); font-style: italic; }
.dataset-file-viewer__token--keyword { color: rgb(var(--v-theme-primary)); font-weight: 600; }
.dataset-file-viewer__token--key { color: rgb(var(--v-theme-primary)); }
.dataset-file-viewer__token--string { color: rgb(var(--v-theme-success)); }
.dataset-file-viewer__token--number { color: rgb(var(--v-theme-info)); }

</style>
