<template>
  <section class="code-file-panel" :class="{ 'code-file-panel--repository': persistentTree, 'code-file-panel--directory': compactDirectory }">
    <nav
      v-if="(entries.length || currentPath || file) && (!compactDirectory || file || entries.length >= 5)"
      class="code-file-panel__path"
      :aria-label="t('training_core.codeWorkspace.fields.path')"
    >
      <div v-if="!persistentTree" class="code-file-panel__crumbs">
        <button type="button" class="code-file-panel__crumb code-file-panel__crumb--root" @click="emit('openDirectory', '')">
          <v-icon icon="mdi-folder-outline" size="15" aria-hidden="true" />
          <span>{{ repositoryName }}</span>
        </button>
        <template v-for="part in breadcrumbs" :key="part.path">
          <span class="code-file-panel__sep" aria-hidden="true">/</span>
          <button type="button" class="code-file-panel__crumb" @click="emit('openDirectory', part.path)">{{ part.name }}</button>
        </template>
        <template v-if="file">
          <span class="code-file-panel__sep" aria-hidden="true">/</span>
          <strong class="code-file-panel__current">{{ fileName(file.path) }}</strong>
        </template>
      </div>

      <div v-if="file" class="code-file-panel__tools">
        <button
          type="button"
          v-if="!persistentTree"
          class="code-file-panel__tool-btn"
          @click="emit('closeFile')"
        >
          <v-icon icon="mdi-arrow-left" size="14" aria-hidden="true" />
          <span>{{ t('training_core.codeWorkspace.actions.backToFiles', '返回目录') }}</span>
        </button>

        <button
          v-if="entries.length && !persistentTree"
          type="button"
          class="code-file-panel__tool-btn"
          :class="{ 'code-file-panel__tool-btn--active': siblingRailOpen }"
          :aria-pressed="siblingRailOpen"
          @click="siblingRailOpen = !siblingRailOpen"
        >
          <v-icon icon="mdi-file-tree-outline" size="14" aria-hidden="true" />
          <span class="d-none d-sm-inline">{{ t('training_core.codeWorkspace.files.sidebar', '文件树') }}</span>
        </button>

        <div v-if="previewKind === 'text' && isMarkdown" class="code-file-panel__mode" role="group">
          <button
            type="button"
            class="code-file-panel__mode-btn"
            :class="{ 'is-active': markdownMode === 'rendered' }"
            :aria-pressed="markdownMode === 'rendered'"
            @click="markdownMode = 'rendered'"
          >{{ t('training_core.codeWorkspace.files.previewMode', '预览') }}</button>
          <button
            type="button"
            class="code-file-panel__mode-btn"
            :class="{ 'is-active': markdownMode === 'raw' }"
            :aria-pressed="markdownMode === 'raw'"
            @click="markdownMode = 'raw'"
          >{{ t('training_core.codeWorkspace.files.rawMode', '源码') }}</button>
        </div>

        <v-btn v-if="canEditFile" size="small" variant="tonal" color="primary" prepend-icon="mdi-pencil-outline" @click="emit('editFile')">
          {{ t('training_core.codeWorkspace.editor.edit', '编辑文件') }}
        </v-btn>
        <span v-if="languageLabel" class="code-file-panel__lang-chip">{{ languageLabel }}</span>

        <span class="code-file-panel__file-meta">
          <template v-if="previewKind === 'text'">{{ t('training_core.codeWorkspace.files.lines', '{count} 行', { count: lines.length }) }} · </template>
          {{ formatSize(file.size_bytes) }}
        </span>

        <v-btn
          v-if="previewKind === 'text' && (!isMarkdown || markdownMode === 'raw')"
          icon="mdi-wrap"
          size="x-small"
          variant="text"
          :color="wrapLines ? 'primary' : undefined"
          :aria-pressed="wrapLines"
          :aria-label="t('training_core.codeWorkspace.actions.toggleWrap', '自动换行')"
          :title="t('training_core.codeWorkspace.actions.toggleWrap', '自动换行')"
          @click="wrapLines = !wrapLines"
        />
        <v-btn
          v-if="previewKind === 'text'"
          :icon="copied ? 'mdi-check' : 'mdi-content-copy'"
          size="x-small"
          variant="text"
          :color="copied ? 'success' : undefined"
          :aria-label="t('training_core.codeWorkspace.actions.copyContent')"
          :title="t('training_core.codeWorkspace.actions.copyContent')"
          @click="copyContent"
        />
        <v-btn
          v-if="decoded"
          icon="mdi-download"
          size="x-small"
          variant="text"
          :aria-label="t('training_core.codeWorkspace.actions.downloadFile', '下载文件')"
          :title="t('training_core.codeWorkspace.actions.downloadFile', '下载文件')"
          @click="downloadFile"
        />
        <v-btn
          class="code-file-panel__close"
          icon="mdi-close"
          size="x-small"
          variant="text"
          :aria-label="t('training_core.codeWorkspace.actions.closeFile')"
          :title="t('training_core.codeWorkspace.actions.closeFile')"
          @click="emit('closeFile')"
        />
      </div>

      <div v-else class="code-file-panel__tools">
        <span class="code-file-panel__dir-summary">{{ directorySummary }}</span>
        <v-text-field
          v-if="entries.length >= 5"
          v-model="fileFilter"
          class="code-file-panel__search"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.codeWorkspace.files.filterPlaceholder', '筛选文件...')"
        />
      </div>
    </nav>

    <div v-if="loading || fileLoading" class="code-file-panel__state">
      <v-progress-linear indeterminate height="2" color="primary" />
      <span>{{ t('training_core.codeWorkspace.state.loading') }}</span>
    </div>

    <v-alert v-else-if="errorMessage" type="warning" variant="tonal" density="compact" class="ma-3" role="alert">
      <div class="code-file-panel__alert">
        <span>{{ errorMessage }}</span>
        <v-btn size="small" variant="text" @click="emit('retry')">{{ t('training_core.codeWorkspace.actions.retry') }}</v-btn>
      </div>
    </v-alert>

    <template v-else-if="file">
      <div class="code-file-panel__viewer-layout" :class="{ 'code-file-panel__viewer-layout--with-rail': !persistentTree && siblingRailOpen && entries.length }">
        <aside v-if="!persistentTree && siblingRailOpen && entries.length" class="code-file-panel__rail" :aria-label="t('training_core.codeWorkspace.files.sidebar', '文件树')">
          <div class="code-file-panel__rail-header">
            <span>{{ currentPath ? fileName(currentPath) : t('training_core.codeWorkspace.files.title', '文件') }}</span>
            <span class="code-file-panel__rail-count">{{ sortedEntries.length }}</span>
          </div>
          <ul class="code-file-panel__rail-list">
            <li v-if="currentPath">
              <button type="button" class="code-file-panel__rail-item" @click="emit('openDirectory', parentPath)">
                <v-icon icon="mdi-folder-arrow-up-outline" size="15" class="code-file-panel__icon--dir" aria-hidden="true" />
                <span>..</span>
              </button>
            </li>
            <li v-for="entry in sortedEntries" :key="entry.path">
              <button
                type="button"
                class="code-file-panel__rail-item"
                :class="{ 'code-file-panel__rail-item--active': entry.path === file.path }"
                :title="entry.name"
                @click="entry.kind === 'directory' ? emit('openDirectory', entry.path) : emit('openFile', entry.path)"
              >
                <v-icon
                  :icon="entryPresentation(entry).icon"
                  size="15"
                  :class="`code-file-panel__icon--${entryPresentation(entry).tone}`"
                  aria-hidden="true"
                />
                <span class="code-file-panel__rail-name">{{ entry.name }}</span>
              </button>
            </li>
          </ul>
        </aside>

        <div class="code-file-panel__viewer-main">
          <div v-if="truncatedHint" class="code-file-panel__hint">
            <v-icon icon="mdi-information-outline" size="14" aria-hidden="true" />
            <span>{{ truncatedHint }}</span>
          </div>
          <div v-if="previewKind === 'image'" class="code-file-panel__image">
            <img :src="`data:${imageMime};base64,${file.content}`" :alt="file.path" />
          </div>
          <div v-else-if="previewKind === 'text' && isMarkdown && markdownMode === 'rendered'" class="code-file-panel__markdown">
            <DatasetCardMarkdown :source="decodedText" :show-header="false" />
          </div>
          <ol
            v-else-if="previewKind === 'text'"
            class="code-file-panel__code"
            :class="{ 'code-file-panel__code--wrap': wrapLines }"
            :aria-label="file.path"
          >
            <li v-for="(lineTokens, index) in highlightedLines" :key="`${file.path}-${index}`" class="code-file-panel__line">
              <span class="code-file-panel__line-number" aria-hidden="true">{{ index + 1 }}</span>
              <code><template v-if="lines[index]"><span
                v-for="(token, tokenIndex) in lineTokens"
                :key="tokenIndex"
                :class="token.kind !== 'plain' ? `code-hl--${token.kind}` : undefined"
              >{{ token.text }}</span></template><template v-else>{{ ' ' }}</template></code>
            </li>
          </ol>
          <div v-else class="code-file-panel__state">
            <v-icon icon="mdi-file-lock-outline" size="30" aria-hidden="true" />
            <span>{{ t('training_core.codeWorkspace.state.binary') }}</span>
            <v-btn
              v-if="decoded"
              size="small"
              color="primary"
              variant="tonal"
              prepend-icon="mdi-download"
              @click="downloadFile"
            >
              {{ t('training_core.codeWorkspace.actions.downloadFile', '下载文件') }}
            </v-btn>
          </div>
        </div>
      </div>
    </template>

    <div v-else-if="emptyRepository" class="code-file-panel__state">
      <StateIllustration name="no-files" :width="132" />
      <span>{{ t('training_core.codeSource.noCommits', '该分支尚无可用提交') }}</span>
    </div>
    <div v-else-if="treeReady && !entries.length" class="code-file-panel__state">
      <StateIllustration name="no-files" :width="132" />
      <span>{{ t('training_core.codeWorkspace.state.emptyDirectory') }}</span>
    </div>

    <div v-else-if="normalizedFilter && !filteredEntries.length" class="code-file-panel__state">
      <v-icon icon="mdi-file-search-outline" size="28" aria-hidden="true" />
      <span>{{ t('training_core.codeWorkspace.files.emptyFilter', '当前目录没有匹配的文件') }}</span>
      <v-btn size="small" variant="text" @click="fileFilter = ''">
        {{ t('training_core.codeWorkspace.files.clearFilter', '清除筛选') }}
      </v-btn>
    </div>

    <div v-else-if="treeReady" class="code-file-panel__table">
      <div class="code-file-panel__table-head" aria-hidden="true">
        <span>{{ t('training_core.codeWorkspace.files.headers.name', '名称') }}</span>
        <span class="code-file-panel__col-type">{{ t('training_core.codeWorkspace.files.headers.type', '类型') }}</span>
        <span class="text-end">{{ t('training_core.codeWorkspace.files.headers.size', '大小') }}</span>
      </div>
      <ul class="code-file-panel__entries">
        <li v-if="currentPath && !normalizedFilter" class="code-file-panel__entry">
          <button type="button" class="code-file-panel__entry-button" @click="emit('openDirectory', parentPath)">
            <span class="code-file-panel__cell-name">
              <v-icon icon="mdi-folder-arrow-up-outline" size="17" class="code-file-panel__icon--dir" aria-hidden="true" />
              <span class="code-file-panel__entry-name code-file-panel__entry-name--dir">..</span>
            </span>
            <span class="code-file-panel__col-type code-file-panel__entry-muted">{{ t('training_core.codeWorkspace.files.parentDir', '上级目录') }}</span>
            <span class="code-file-panel__entry-size" />
          </button>
        </li>
        <li v-for="entry in filteredEntries" :key="entry.path" class="code-file-panel__entry">
          <button
            type="button"
            class="code-file-panel__entry-button"
            :title="entry.path"
            @click="entry.kind === 'directory' ? emit('openDirectory', entry.path) : emit('openFile', entry.path)"
          >
            <span class="code-file-panel__cell-name">
              <v-icon
                :icon="entryPresentation(entry).icon"
                size="17"
                :class="`code-file-panel__icon--${entryPresentation(entry).tone}`"
                aria-hidden="true"
              />
              <span class="code-file-panel__entry-name" :class="{ 'code-file-panel__entry-name--dir': entry.kind === 'directory' }">{{ entry.name }}</span>
            </span>
            <span class="code-file-panel__col-type">
              <span v-if="entry.kind === 'directory'" class="code-file-panel__type-chip code-file-panel__type-chip--dir">
                {{ t('training_core.codeWorkspace.files.folderType', '文件夹') }}
              </span>
              <span v-else-if="entryPresentation(entry).formatLabel" class="code-file-panel__type-chip">
                {{ entryPresentation(entry).formatLabel }}
              </span>
            </span>
            <span class="code-file-panel__entry-meta">
              <span class="code-file-panel__entry-size">{{ entry.kind === 'file' ? formatSize(entry.size_bytes) : '—' }}</span>
              <v-icon icon="mdi-chevron-right" size="15" class="code-file-panel__entry-chevron" aria-hidden="true" />
            </span>
          </button>
        </li>
      </ul>
    </div>
  </section>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { detectPluginEditorLanguage, tokenizePluginCodeLines } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../../composables/useTrainingApi.ts'
import { formatSize } from '../../composables/useFormatting.ts'
import type { CodeFileContent, CodeTreeEntry } from '../../composables/codeDeliveryParsers.ts'
import {
  decodeBase64Bytes,
  decodeUtf8Text,
  detectCodeLanguage,
  isMarkdownFilePath,
  languageBadgeLabel,
  presentCodeEntry,
  tokenizeCodeLines,
  type CodeToken,
} from '../../utils/codeSyntaxHighlight.ts'
import DatasetCardMarkdown from '../DatasetCardMarkdown.vue'

const props = withDefaults(defineProps<{
  entries: CodeTreeEntry[]
  currentPath: string
  breadcrumbs: { name: string; path: string }[]
  file: CodeFileContent | null
  loading?: boolean
  treeReady?: boolean
  emptyRepository?: boolean
  fileLoading?: boolean
  errorMessage?: string
  repositoryName?: string
  canEditFile?: boolean
  persistentTree?: boolean
  compactDirectory?: boolean
}>(), {
  loading: false,
  treeReady: true,
  emptyRepository: false,
  fileLoading: false,
  errorMessage: '',
  repositoryName: '',
})

const emit = defineEmits<{
  openDirectory: [path: string]
  openFile: [path: string]
  closeFile: []
  retry: []
  editFile: []
}>()

const { t } = useTrainingI18n()
const { showSuccess } = useTrainingApi()
const copied = ref(false)
const fileFilter = ref('')
const siblingRailOpen = ref(false)
const wrapLines = ref(false)
const markdownMode = ref<'rendered' | 'raw'>('rendered')
let copiedTimer: ReturnType<typeof setTimeout> | null = null

const parentPath = computed(() => props.currentPath.split('/').slice(0, -1).join('/'))
const normalizedFilter = computed(() => (fileFilter.value || '').trim().toLowerCase())

const sortedEntries = computed(() =>
  [...props.entries].sort((left, right) => {
    if (left.kind !== right.kind) return left.kind === 'directory' ? -1 : 1
    return left.name.localeCompare(right.name, undefined, { sensitivity: 'base' })
  }),
)

const filteredEntries = computed(() => {
  const q = normalizedFilter.value
  if (!q) return sortedEntries.value
  return sortedEntries.value.filter(entry => entry.name.toLowerCase().includes(q))
})

const directorySummary = computed(() => {
  const dirs = props.entries.filter(item => item.kind === 'directory').length
  const files = props.entries.filter(item => item.kind === 'file')
  const totalBytes = files.reduce((sum, item) => sum + (item.size_bytes || 0), 0)
  if (dirs && files.length) {
    return t('training_core.codeWorkspace.files.summaryBoth', '{dirs} 个目录 · {files} 个文件 · {size}', {
      dirs,
      files: files.length,
      size: formatSize(totalBytes),
    })
  }
  if (dirs) {
    return t('training_core.codeWorkspace.files.summaryDirs', '{dirs} 个目录', { dirs })
  }
  return t('training_core.codeWorkspace.files.summaryFiles', '{files} 个文件 · {size}', {
    files: files.length,
    size: formatSize(totalBytes),
  })
})

const decoded = computed(() => (props.file ? decodeBase64Bytes(props.file.content) : null))

const imageMime = computed(() => {
  const bytes = decoded.value
  if (!bytes || bytes.length < 12) return ''
  if (bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47) return 'image/png'
  if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return 'image/jpeg'
  if (bytes[0] === 0x47 && bytes[1] === 0x49 && bytes[2] === 0x46) return 'image/gif'
  if (bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[8] === 0x57 && bytes[9] === 0x45) return 'image/webp'
  return ''
})

const decodedText = computed(() => decodeUtf8Text(decoded.value) ?? '')

const previewKind = computed<'text' | 'image' | 'binary'>(() => {
  const bytes = decoded.value
  if (!bytes) return 'binary'
  if (bytes.length === 0 && props.file?.size_bytes === 0) return 'text'
  if (imageMime.value) return 'image'
  return decodeUtf8Text(bytes) !== null ? 'text' : 'binary'
})

const lines = computed(() => (previewKind.value === 'text' ? decodedText.value.split(/\r?\n/) : []))
const detectedLanguage = computed(() => (props.file ? detectCodeLanguage(props.file.path) : 'plain'))
const monacoLanguage = computed(() => props.file ? detectPluginEditorLanguage(props.file.path) : 'plaintext')
const additionalLanguageLabels: Record<string, string> = { go: 'Go', java: 'Java', c: 'C', cpp: 'C++', html: 'HTML', xml: 'XML', css: 'CSS', ini: 'INI', bat: 'Batch', powershell: 'PowerShell', requirements: 'Requirements', 'known-hosts': 'Known hosts' }
const languageLabel = computed(() => languageBadgeLabel(detectedLanguage.value) || additionalLanguageLabels[monacoLanguage.value] || '')
const isMarkdown = computed(() => Boolean(props.file && isMarkdownFilePath(props.file.path)))
const monacoTokens = ref<CodeToken[][] | null>(null)
watch([lines, monacoLanguage, detectedLanguage], async ([source, language, local], _previous, onCleanup) => {
  monacoTokens.value = null
  // Keep the quick GitHub-style static preview for languages already covered.
  if (local !== 'plain' || language === 'plaintext') return
  let current = true
  onCleanup(() => { current = false })
  try {
    const result = await tokenizePluginCodeLines(source, language)
    if (current) monacoTokens.value = result
  } catch { /* Plain text remains readable when language assets are unavailable. */ }
}, { immediate: true })
const highlightedLines = computed(() =>
  previewKind.value === 'text' ? monacoTokens.value || tokenizeCodeLines(lines.value, detectedLanguage.value) : [],
)

const truncatedHint = computed(() =>
  props.file && props.file.size_bytes > (decoded.value?.length || 0)
    ? t('training_core.codeWorkspace.state.truncated')
    : '',
)

function fileName(path: string): string {
  return path.split('/').at(-1) || path
}

function entryPresentation(entry: CodeTreeEntry) {
  return presentCodeEntry(entry)
}

async function copyContent(): Promise<void> {
  if (!decodedText.value || typeof navigator === 'undefined' || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(decodedText.value)
    copied.value = true
    showSuccess(t('training_core.codeWorkspace.actions.contentCopied'))
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copied.value = false }, 1800)
  } catch {
    // clipboard denied
  }
}

function downloadFile(): void {
  if (!props.file || !decoded.value || typeof URL === 'undefined') return
  const bytesCopy = new Uint8Array(decoded.value.byteLength)
  bytesCopy.set(decoded.value)
  const blob = new Blob([bytesCopy], { type: imageMime.value || 'application/octet-stream' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = fileName(props.file.path)
  anchor.click()
  setTimeout(() => { URL.revokeObjectURL(url) }, 1000)
}

watch(() => props.currentPath, () => {
  fileFilter.value = ''
})

watch(() => props.file?.path, () => {
  markdownMode.value = 'rendered'
})

onBeforeUnmount(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
</script>

<style scoped>
.code-file-panel {
  --hl-keyword: #c678dd;
  --hl-builtin: #0550ae;
  --hl-string: #116329;
  --hl-comment: #6e7781;
  --hl-number: #953800;
  --hl-key: #0550ae;
  --hl-decorator: #8250df;
  --hl-heading: #0550ae;
  display: flex;
  flex-direction: column;
  min-width: 0;
  background: rgb(var(--v-theme-surface));
}

:global(.v-theme--dark .code-file-panel) {
  --hl-keyword: #d2a8ff;
  --hl-builtin: #79c0ff;
  --hl-string: #a5d6ff;
  --hl-comment: #8b949e;
  --hl-number: #f2cc60;
  --hl-key: #7ee787;
  --hl-decorator: #ffa657;
  --hl-heading: #79c0ff;
}

.code-file-panel__path {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  flex-wrap: wrap;
  min-height: 42px;
  padding: 6px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 16%, rgb(var(--v-theme-surface)));
  font-size: 13px;
}

.code-file-panel__crumbs {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  min-width: 0;
}

.code-file-panel__crumb {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 4px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: rgb(var(--v-theme-primary));
  font-size: 12.5px;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  overflow-wrap: anywhere;
}

.code-file-panel__crumb--root {
  font-weight: 600;
}

.code-file-panel__crumb:hover {
  background: rgba(var(--v-theme-primary), 0.08);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.code-file-panel__sep {
  color: rgba(var(--v-theme-on-surface), 0.4);
}

.code-file-panel__current {
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.code-file-panel__tools {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-left: auto;
}

.code-file-panel__dir-summary {
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.code-file-panel__search {
  width: 200px;
}

.code-file-panel__search :deep(.v-field) {
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  font-size: 12px;
}

.code-file-panel__search :deep(.v-field__input) {
  min-height: 28px;
  padding-top: 2px;
  padding-bottom: 2px;
}

.code-file-panel__search :deep(.v-field__outline) {
  --v-field-border-opacity: 0.2;
}

.code-file-panel__tool-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 8px;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.84);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.code-file-panel__tool-btn:hover,
.code-file-panel__tool-btn--active {
  border-color: rgba(var(--v-theme-primary), 0.45);
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.08);
}

.code-file-panel__lang-chip {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 7px;
  border-radius: 5px;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
  font-size: 11px;
  font-weight: 600;
}

.code-file-panel__file-meta {
  margin-inline: 2px;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.code-file-panel--repository { display: flex; flex-direction: column; min-block-size: 0; }
.code-file-panel--repository .code-file-panel__viewer-layout { flex: 1 1 0; min-block-size: 0; }
.code-file-panel--repository .code-file-panel__viewer-main { display: flex; flex-direction: column; min-block-size: 0; overflow: auto; overscroll-behavior: contain; }
.code-file-panel--repository .code-file-panel__markdown,
.code-file-panel--repository .code-file-panel__code { flex: 1 1 auto; max-block-size: none; overflow: visible; }
.code-file-panel--repository .code-file-panel__path { flex: none; padding: 8px 12px; justify-content: flex-start; }
.code-file-panel--repository .code-file-panel__tools { flex-wrap: wrap; width: 100%; justify-content: flex-start; min-width: 0; }
.code-file-panel--repository .code-file-panel__mode { margin-inline-end: auto; }
.code-file-panel--directory .code-file-panel__state { min-block-size: 110px; }
.code-file-panel--directory .code-file-panel__path { justify-content: flex-end; }
.code-file-panel--directory .code-file-panel__tools { width: auto; justify-content: flex-end; }
.code-file-panel__mode {
  display: inline-flex;
  align-items: center;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
}

.code-file-panel__mode-btn {
  border: 0;
  padding: 0 9px;
  height: 24px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
}

.code-file-panel__mode-btn + .code-file-panel__mode-btn {
  border-left: 1px solid rgba(var(--v-border-color), 0.16);
}

.code-file-panel__mode-btn.is-active {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.code-file-panel__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  min-height: 200px;
  padding: 24px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  text-align: center;
  font-size: 13px;
}

.code-file-panel__alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.code-file-panel__hint {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 7px 14px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: rgba(var(--v-theme-info), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: 12px;
}

.code-file-panel__table {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.code-file-panel__table-head {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 120px 104px;
  gap: 12px;
  align-items: center;
  padding: 7px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  background: rgba(var(--v-theme-surface-variant), 0.1);
  color: rgba(var(--v-theme-on-surface), 0.54);
  font-size: 11.5px;
  font-weight: 600;
}

.code-file-panel__entries {
  margin: 0;
  padding: 0;
  list-style: none;
}

.code-file-panel__entry + .code-file-panel__entry {
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.1));
}

.code-file-panel__entry-button {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 120px 104px;
  gap: 12px;
  align-items: center;
  width: 100%;
  min-height: 40px;
  padding: 8px 16px;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.code-file-panel__entry-button:hover,
.code-file-panel__entry-button:focus-visible {
  background: rgba(var(--v-theme-primary), 0.06);
}
.code-file-panel__entry-button:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: -2px; }

.code-file-panel__entry-button:hover .code-file-panel__entry-name {
  color: rgb(var(--v-theme-primary));
}

.code-file-panel__cell-name {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.code-file-panel__icon--dir { flex-shrink: 0; color: rgb(var(--v-theme-primary)); }
.code-file-panel__icon--python { flex-shrink: 0; color: rgb(var(--v-theme-info)); }
.code-file-panel__icon--markdown { flex-shrink: 0; color: rgb(var(--v-theme-primary)); }
.code-file-panel__icon--config { flex-shrink: 0; color: rgb(var(--v-theme-warning)); }
.code-file-panel__icon--shell { flex-shrink: 0; color: rgb(var(--v-theme-success)); }
.code-file-panel__icon--docker { flex-shrink: 0; color: rgb(var(--v-theme-info)); }
.code-file-panel__icon--image { flex-shrink: 0; color: rgb(var(--v-theme-secondary)); }
.code-file-panel__icon--code { flex-shrink: 0; color: rgb(var(--v-theme-info)); }
.code-file-panel__icon--doc { flex-shrink: 0; color: rgba(var(--v-theme-on-surface), 0.62); }

.code-file-panel__entry-name {
  min-width: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.code-file-panel__entry-name--dir {
  font-weight: 600;
}

.code-file-panel__entry-muted {
  color: rgba(var(--v-theme-on-surface), 0.54);
  font-size: 12px;
}

.code-file-panel__type-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 5px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
}

.code-file-panel__type-chip--dir {
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
}

.code-file-panel__entry-meta {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
}

.code-file-panel__entry-size {
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.code-file-panel__entry-chevron {
  color: rgba(var(--v-theme-on-surface), 0.36);
  opacity: 0;
  transition: opacity 0.12s ease, transform 0.12s ease;
}

.code-file-panel__entry-button:hover .code-file-panel__entry-chevron {
  opacity: 1;
  color: rgb(var(--v-theme-primary));
  transform: translateX(2px);
}

.code-file-panel__viewer-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
}

.code-file-panel__viewer-layout--with-rail {
  grid-template-columns: 220px minmax(0, 1fr);
}

.code-file-panel__rail {
  min-width: 0;
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 12%, rgb(var(--v-theme-surface)));
  max-height: 600px;
  overflow-y: auto;
}

.code-file-panel__rail-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.1));
  color: rgba(var(--v-theme-on-surface), 0.65);
  font-size: 11.5px;
  font-weight: 600;
}

.code-file-panel__rail-count {
  font-variant-numeric: tabular-nums;
  opacity: 0.72;
}

.code-file-panel__rail-list {
  margin: 0;
  padding: 4px;
  list-style: none;
}

.code-file-panel__rail-item {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.84);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}

.code-file-panel__rail-item:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.code-file-panel__rail-item--active {
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.code-file-panel__rail-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.code-file-panel__viewer-main {
  min-width: 0;
}

.code-file-panel__markdown {
  max-height: 600px;
  overflow: auto;
}

.code-file-panel__code {
  margin: 0;
  padding: 10px 0;
  max-height: 600px;
  overflow: auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  line-height: 1.65;
  list-style: none;
  tab-size: 2;
}

.code-file-panel__line {
  display: grid;
  grid-template-columns: 3.4rem minmax(max-content, 1fr);
  min-width: max-content;
  min-height: 1.65em;
  padding-right: 16px;
  white-space: pre;
}

.code-file-panel__code--wrap .code-file-panel__line {
  grid-template-columns: 3.4rem minmax(0, 1fr);
  min-width: 0;
  white-space: pre-wrap;
}

.code-file-panel__code--wrap .code-file-panel__line code {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.code-file-panel__line:hover {
  background: rgba(var(--v-theme-on-surface), 0.035);
}

.code-file-panel__line-number {
  padding-right: 12px;
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  color: rgba(var(--v-theme-on-surface), 0.42);
  text-align: right;
  font-variant-numeric: tabular-nums;
  user-select: none;
}

.code-file-panel__line code {
  padding-left: 14px;
  color: inherit;
  white-space: pre;
}

.code-hl--keyword { color: var(--hl-keyword); font-weight: 500; }
.code-hl--builtin { color: var(--hl-builtin); }
.code-hl--string { color: var(--hl-string); }
.code-hl--comment { color: var(--hl-comment); font-style: italic; }
.code-hl--number { color: var(--hl-number); }
.code-hl--key { color: var(--hl-key); font-weight: 500; }
.code-hl--decorator { color: var(--hl-decorator); }
.code-hl--heading { color: var(--hl-heading); font-weight: 700; }

.code-file-panel__image {
  display: flex;
  justify-content: center;
  padding: 24px;
  background: rgba(var(--v-theme-surface-variant), 0.12);
}

.code-file-panel__image img {
  max-width: 100%;
  max-height: 560px;
  border-radius: 6px;
  object-fit: contain;
}

@media (max-width: 860px) {
  .code-file-panel__viewer-layout--with-rail {
    grid-template-columns: minmax(0, 1fr);
  }

  .code-file-panel__rail {
    border-right: 0;
    border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
    max-height: 180px;
  }
}

@media (max-width: 600px) {
  .code-file-panel__table-head,
  .code-file-panel__entry-button {
    grid-template-columns: minmax(0, 1fr) 86px;
    padding-inline: 12px;
  }

  .code-file-panel__col-type {
    display: none;
  }

  .code-file-panel__search {
    width: 100%;
  }

  .code-file-panel__code { max-height: 380px; }
  .code-file-panel__entry-button { min-height: 42px; }
}
@container repo-code (max-width: 600px) {
  .code-file-panel--directory .code-file-panel__table-head,
  .code-file-panel--directory .code-file-panel__entry-button { grid-template-columns: minmax(0, 1fr) 86px; padding-inline: 12px; }
  .code-file-panel--directory .code-file-panel__col-type { display: none; }
  .code-file-panel--directory .code-file-panel__tools { inline-size: 100%; }
  .code-file-panel--directory .code-file-panel__search { flex: 1 1 150px; min-inline-size: 0; }
}
@media (pointer: coarse) { .code-file-panel--directory .code-file-panel__entry-button { min-block-size: 44px; } }
</style>
