<template>
  <div class="dataset-version-diff">
    <v-alert v-if="catalogError" type="error" variant="tonal" density="compact" class="mb-3">
      {{ catalogError }}
      <template #append><v-btn variant="text" size="small" @click="loadVersions">{{ t('training_core.common.actions.retry') }}</v-btn></template>
    </v-alert>
    <div class="dataset-version-diff__selectors">
      <v-select
        v-model="fromVersionId"
        :items="versions"
        item-title="label"
        item-value="id"
        :label="t('training_core.datasetVersionDiff.fields.baseVersion', '基准版本 (base)')"
        density="compact"
        variant="outlined"
        hide-details
        style="max-width: 260px"
      />
      <v-icon class="mx-2">mdi-arrow-right-bold</v-icon>
      <v-select
        v-model="toVersionId"
        :items="versions"
        item-title="label"
        item-value="id"
        :label="t('training_core.datasetVersionDiff.fields.compareVersion', '对比版本 (compare)')"
        density="compact"
        variant="outlined"
        hide-details
        style="max-width: 260px"
      />
      <v-btn
        color="primary"
        variant="tonal"
        class="ml-3"
        :loading="loading"
        :disabled="!fromVersionId || !toVersionId || fromVersionId === toVersionId"
        @click="loadDiff"
      >{{ t('training_core.datasetVersionDiff.actions.compare', '对比') }}</v-btn>
    </div>

    <div v-if="diff" class="dataset-version-diff__summary">
      <v-chip size="small" color="success" variant="tonal" prepend-icon="mdi-plus">+{{ diff.summary.added }} {{ t('training_core.datasetVersionDiff.summary.added', '新增') }}</v-chip>
      <v-chip size="small" color="error" variant="tonal" prepend-icon="mdi-minus">-{{ diff.summary.removed }} {{ t('training_core.datasetVersionDiff.summary.removed', '删除') }}</v-chip>
      <v-chip size="small" color="warning" variant="tonal" prepend-icon="mdi-pencil">~{{ diff.summary.modified }} {{ t('training_core.datasetVersionDiff.summary.modified', '修改') }}</v-chip>
      <v-chip size="small" variant="tonal" prepend-icon="mdi-equal">{{ diff.summary.unchanged }} {{ t('training_core.datasetVersionDiff.summary.unchanged', '不变') }}</v-chip>
    </div>

    <v-divider v-if="diff" class="my-2" />

    <div v-if="diff" class="dataset-version-diff__body">
      <div class="dataset-version-diff__file-list">
        <v-list density="compact" class="pa-0">
          <v-list-item
            v-for="file in diffFiles"
            :key="file.path"
            :prepend-icon="changeIcon(file.change)"
            :title="file.path"
            :subtitle="file.changeLabel"
            @click="selectedFile = file"
            :class="{ 'v-list-item--active': selectedFile?.path === file.path }"
          />
        </v-list>
      </div>

      <div class="dataset-version-diff__detail">
        <div v-if="!selectedFile" class="pa-6 text-center text-body-2 text-medium-emphasis">
          {{ t('training_core.datasetVersionDiff.empty.selectFile', '选择左侧文件查看 diff') }}
        </div>
        <div v-else-if="selectedFile.change === 'removed'" class="pa-4">
          <v-alert type="error" density="compact" variant="tonal">
            {{ t('training_core.datasetVersionDiff.messages.fileRemoved', '文件已在新版本中删除') }}
          </v-alert>
        </div>
        <div v-else-if="selectedFile.change === 'added'" class="pa-4">
          <v-alert type="success" density="compact" variant="tonal">
            {{ t('training_core.datasetVersionDiff.messages.fileAdded', '新增文件') }}
          </v-alert>
          <DatasetFileViewer
            :project-id="projectId"
            :dataset-id="datasetId"
            :version-id="toVersionId"
            :file-path="selectedFile.path"
          />
        </div>
        <div v-else-if="selectedFile.change === 'modified'">
          <div v-if="blobDiffLoading" class="pa-6 text-center text-body-2 text-medium-emphasis">{{ t('training_core.datasetVersionDiff.loading.diff', '加载 diff...') }}</div>
          <div v-else-if="blobDiffError" class="pa-4">
            <v-alert type="warning" density="compact" variant="tonal">{{ blobDiffError }}</v-alert>
            <div v-if="selectedFile.from_hash && selectedFile.to_hash && selectedFile.from_hash !== selectedFile.to_hash" class="mt-3 binary-hash-compare">
              <div class="text-caption text-medium-emphasis mb-1">{{ t('training_core.datasetVersionDiff.labels.hashCompare', 'Hash 对比') }}:</div>
              <div class="d-flex align-center ga-2">
                <code class="text-caption hash-chip hash-chip--old">{{ shortHash(selectedFile.from_hash) }}</code>
                <v-icon size="small">mdi-arrow-right</v-icon>
                <code class="text-caption hash-chip hash-chip--new">{{ shortHash(selectedFile.to_hash) }}</code>
              </div>
            </div>
          </div>
          <div v-else-if="blobDiffContent" class="dataset-version-diff__unified">
            <pre class="dataset-version-diff__pre"><code>{{ blobDiffContent }}</code></pre>
          </div>
        </div>
      </div>
    </div>

    <div v-else-if="loading" class="text-center py-8 text-body-2 text-medium-emphasis">{{ t('training_core.datasetVersionDiff.loading.compare', '正在对比...') }}</div>
    <div v-else class="text-center py-8 text-body-2 text-medium-emphasis">
      {{ t('training_core.datasetVersionDiff.empty.selectVersions', '选择两个版本并点击“对比”') }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, computed, watch } from 'vue'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { loadDatasetVersions } from '../composables/loadDatasetVersions.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatSize } from '../composables/useFormatting.ts'
import { resolveDatasetVersionCompareSelection } from '../utils/datasetVersionCompare.ts'
import DatasetFileViewer from './DatasetFileViewer.vue'

const props = defineProps<{
  projectId: string
  datasetId: string
  initialVersionId?: string
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

type DatasetFileChange = 'added' | 'removed' | 'modified'

interface DatasetVersionPayload {
  id?: string | number | null
  version?: string | null
  created_at?: string | null
}

interface VersionOption {
  id: string
  label: string
  created_at: string
}

interface DiffPayloadFile {
  path: string
  from_hash: string
  to_hash: string
  from_size: number
  to_size: number
  mime_type: string
}

interface DiffSummary {
  added: number
  removed: number
  modified: number
  unchanged: number
}

interface DiffState {
  summary: DiffSummary
  added: DiffPayloadFile[]
  removed: DiffPayloadFile[]
  modified: DiffPayloadFile[]
}

interface DiffFile {
  path: string
  change: DatasetFileChange
  changeLabel: string
  from_hash: string
  to_hash: string
  from_size: number
  to_size: number
  mime_type: string
}

interface BlobDiffPayload {
  mode: string
  diff: string
}

const versions = ref<VersionOption[]>([])
const catalogError = ref('')
let catalogSerial = 0
const fromVersionId = ref('')
const toVersionId = ref('')
const loading = ref(false)
const diff = ref<DiffState | null>(null)
const selectedFile = ref<DiffFile | null>(null)
const blobDiffContent = ref('')
const blobDiffLoading = ref(false)
const blobDiffError = ref('')

const diffFiles = computed<DiffFile[]>(() => {
  if (!diff.value) return []
  const files: DiffFile[] = []
  for (const a of diff.value.added || []) {
    files.push({
      ...a,
      change: 'added',
      changeLabel: t('training_core.datasetVersionDiff.changeLabels.added', '新增 · {size}', { size: formatSize(a.to_size) }),
    })
  }
  for (const r of diff.value.removed || []) {
    files.push({
      ...r,
      change: 'removed',
      changeLabel: t('training_core.datasetVersionDiff.changeLabels.removed', '删除 · {size}', { size: formatSize(r.from_size) }),
    })
  }
  for (const m of diff.value.modified || []) {
    files.push({
      ...m,
      change: 'modified',
      changeLabel: t(
        'training_core.datasetVersionDiff.changeLabels.modified',
        '修改 · {fromSize} -> {toSize}',
        { fromSize: formatSize(m.from_size), toSize: formatSize(m.to_size) },
      ),
    })
  }
  return files
})

/** 加载可对比的数据集版本并选择默认的 base/compare。 */
async function loadVersions(): Promise<void> {
  const serial = ++catalogSerial
  catalogError.value = ''
  try {
    const rows = await loadDatasetVersions(apiCall, props.projectId, props.datasetId, () => serial === catalogSerial)
    if (serial !== catalogSerial) return
    const items = rows.map(normalizeVersionOption).filter(isVersionOption)
    versions.value = items
    const selection = resolveDatasetVersionCompareSelection(items, props.initialVersionId)
    fromVersionId.value = selection.baseVersionId
    toVersionId.value = selection.compareVersionId
  } catch {
    if (serial !== catalogSerial) return
    versions.value = []
    fromVersionId.value = ''
    toVersionId.value = ''
    catalogError.value = t('training_core.datasetVersions.errors.loadFailed')
  }
}

/** 按当前版本选择读取版本差异。 */
async function loadDiff(): Promise<void> {
  if (!fromVersionId.value || !toVersionId.value || fromVersionId.value === toVersionId.value) return
  loading.value = true
  diff.value = null
  selectedFile.value = null
  try {
    const resp = await apiCall<unknown>(
      c => c.get(trainingEndpoints.datasets.diff(props.datasetId), {
        params: { from: fromVersionId.value, to: toVersionId.value },
      }),
      { silent: true },
    )
    diff.value = normalizeDiffState(resp)
  } catch { diff.value = null }
  finally { loading.value = false }
}

/** 加载单个修改文件的行级 diff，二进制或超大文件使用结构化提示。 */
async function loadBlobDiff(file: DiffFile): Promise<void> {
  if (!file.from_hash || !file.to_hash) {
    blobDiffContent.value = ''
    blobDiffError.value = t('training_core.datasetVersionDiff.errors.missingHash', '缺少文件哈希，无法生成 diff')
    return
  }
  blobDiffLoading.value = true
  blobDiffContent.value = ''
  blobDiffError.value = ''
  try {
    const resp = await apiCall<unknown>(
      c => c.get(trainingEndpoints.datasets.diffBlob(props.datasetId), {
        params: { from_hash: file.from_hash, to_hash: file.to_hash },
      }),
      { silent: true },
    )
    const payload = normalizeBlobDiffPayload(resp)
    const mode = payload.mode
    if (mode === 'unified') {
      blobDiffContent.value = payload.diff || t('training_core.datasetVersionDiff.messages.noDiff', '(无差异)')
    } else if (mode === 'binary') {
      blobDiffError.value = t('training_core.datasetVersionDiff.errors.binary', '二进制文件，无法生成行级 diff')
    } else if (mode === 'too_large') {
      blobDiffError.value = t('training_core.datasetVersionDiff.errors.tooLarge', '文件过大，无法生成行级 diff')
    } else {
      blobDiffError.value = t('training_core.datasetVersionDiff.errors.unavailable', '无法生成 diff')
    }
  } catch (err: unknown) {
    blobDiffError.value = trainingApiErrorMessage(err, t('training_core.datasetVersionDiff.errors.loadFailed', '加载 diff 失败'))
  } finally {
    blobDiffLoading.value = false
  }
}

/** 根据文件变化类型返回图标。 */
function changeIcon(change: string): string {
  if (change === 'added') return 'mdi-plus-circle'
  if (change === 'removed') return 'mdi-minus-circle'
  if (change === 'modified') return 'mdi-pencil-circle'
  return 'mdi-file'
}

/** 缩短文件 hash，避免长文本撑开文件列表。 */
function shortHash(h: string): string {
  if (!h) return ''
  return `${h.slice(0, 12)}...`
}

/** 判断未知值是否为普通对象。 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

/** 将未知值转为字符串，空值返回空字符串。 */
function readString(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

/** 将未知值转为非负数字。 */
function readNumber(value: unknown): number {
  const parsed = Number(value ?? 0)
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0
}

/** 解析单个版本选项，未知字段按空值处理。 */
function normalizeVersionOption(value: unknown): VersionOption | null {
  if (!isRecord(value)) return null
  const payload: DatasetVersionPayload = {
    id: value.id as string | number | null | undefined,
    version: typeof value.version === 'string' ? value.version : null,
    created_at: typeof value.created_at === 'string' ? value.created_at : null,
  }
  const id = readString(payload.id)
  if (!id) return null
  const createdAt = readString(payload.created_at)
  const version = readString(payload.version) || t('training_core.datasetVersionDiff.versionFallback', '未命名版本')
  return {
    id,
    label: `${version} (${formatVersionDate(createdAt)})`,
    created_at: createdAt,
  }
}

/** 类型守卫：确保 filter 后为版本选项。 */
function isVersionOption(value: VersionOption | null): value is VersionOption {
  return value !== null
}

/** 按浏览器语言环境格式化版本日期。 */
function formatVersionDate(value: string): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleDateString(undefined)
}

/** 解析 diff 摘要数字。 */
function normalizeDiffSummary(value: unknown): DiffSummary {
  const source: Record<string, unknown> = isRecord(value) ? value : {}
  return {
    added: readNumber(source.added),
    removed: readNumber(source.removed),
    modified: readNumber(source.modified),
    unchanged: readNumber(source.unchanged),
  }
}

/** 解析 diff 文件条目，缺失 path 的条目不会进入展示列表。 */
function normalizeDiffFile(value: unknown): DiffPayloadFile | null {
  if (!isRecord(value)) return null
  const path = readString(value.path)
  if (!path) return null
  return {
    path,
    from_hash: readString(value.from_hash),
    to_hash: readString(value.to_hash),
    from_size: readNumber(value.from_size),
    to_size: readNumber(value.to_size),
    mime_type: readString(value.mime_type),
  }
}

/** 类型守卫：确保 filter 后为 diff 文件条目。 */
function isDiffPayloadFile(value: DiffPayloadFile | null): value is DiffPayloadFile {
  return value !== null
}

/** 解析 diff 响应为组件内部稳定状态。 */
function normalizeDiffState(value: unknown): DiffState {
  const source: Record<string, unknown> = isRecord(value) ? value : {}
  const added = Array.isArray(source.added) ? source.added : []
  const removed = Array.isArray(source.removed) ? source.removed : []
  const modified = Array.isArray(source.modified) ? source.modified : []
  return {
    summary: normalizeDiffSummary(source.summary),
    added: added.map(normalizeDiffFile).filter(isDiffPayloadFile),
    removed: removed.map(normalizeDiffFile).filter(isDiffPayloadFile),
    modified: modified.map(normalizeDiffFile).filter(isDiffPayloadFile),
  }
}

/** 解析 blob diff 响应。 */
function normalizeBlobDiffPayload(value: unknown): BlobDiffPayload {
  if (!isRecord(value)) return { mode: '', diff: '' }
  return {
    mode: readString(value.mode),
    diff: readString(value.diff),
  }
}

watch(selectedFile, (file) => {
  if (file && file.change === 'modified') {
    void loadBlobDiff(file)
  } else {
    blobDiffContent.value = ''
    blobDiffError.value = ''
  }
})

onBeforeUnmount(() => { ++catalogSerial })
watch(() => [props.projectId, props.datasetId, props.initialVersionId], () => {
  if (props.datasetId) loadVersions()
}, { immediate: true })
</script>

<style scoped>
.dataset-version-diff__selectors {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.dataset-version-diff__summary {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.dataset-version-diff__body {
  display: flex;
  gap: 0;
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-radius: 4px;
  min-height: 400px;
}
.dataset-version-diff__file-list {
  width: 280px;
  min-width: 200px;
  border-right: 1px solid rgba(var(--v-border-color), 0.12);
  overflow-y: auto;
  max-height: 500px;
}
.dataset-version-diff__detail {
  flex: 1;
  overflow: auto;
  max-height: 500px;
}
.dataset-version-diff__pre {
  margin: 0;
  padding: 12px 16px;
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
  background: rgba(var(--v-theme-surface-variant), 0.1);
}
.binary-hash-compare {
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-radius: 4px;
  padding: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.06);
}
.hash-chip {
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  padding: 2px 8px;
  border-radius: 4px;
  background: rgba(var(--v-theme-surface-variant), 0.3);
}
.hash-chip--old { color: rgb(var(--v-theme-error)); }
.hash-chip--new { color: rgb(var(--v-theme-success)); }
</style>
