import { frontendPath } from '@plugin-test-paths'
import { describe, expect, it } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'
import { parseDatasetListResponse } from '@plugin/utils/datasetList'

const pluginRoot = frontendPath(__dirname)

function readPluginSource(relativePath: string): string {
  return fs.readFileSync(path.join(pluginRoot, relativePath), 'utf8')
}

describe('Training dataset frontend wiring', () => {
  it('parses real dataset summary fields and rejects malformed governance payloads', () => {
    const items = parseDatasetListResponse({
      list: [{
        id: 'dataset-1',
        project_id: 'project-1',
        name: 'images',
        archived: false,
        default_branch_name: 'main',
        latest_version_id: 'version-2',
        latest_version: 'v2',
        version_count: 2,
        latest_file_count: 4,
        latest_size_bytes: 240_000_000,
        referenced_job_count: 3,
        governance: { schema: 'available', profile: 'available', quality: 'passed' },
      }],
    })
    expect(items[0]).toMatchObject({ latest_version: 'v2', latest_file_count: 4, referenced_job_count: 3 })
    expect(() => parseDatasetListResponse({ list: [{ id: 'dataset-1', project_id: 'project-1', name: 'images', governance: [] }] })).toThrow()
  })

  it('links the dataset list to the dataset detail page', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    expect(source).toContain('useRouter')
    expect(source).toContain('function openDetail')
    // 详情入口由数据集名按钮承担，不再额外放一个图标按钮。
    expect(source).toContain('dataset-name-link')
    expect(source).toContain('`/plugins/training-core/datasets/${item.id}`')
  })

  it('exposes a dataset resource explorer directly from the dataset list', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    const actions = readPluginSource('components/DatasetRowActions.vue')
    expect(source).toContain('@browse="openResourceExplorer(item)"')
    expect(actions).toContain('mdi-folder-open-outline')
    expect(source).toContain('function openResourceExplorer')
    expect(source).toContain('`/plugins/training-core/datasets/${item.id}/resources`')
    expect(source).toContain('if (item.latest_version_id) query.versionId = item.latest_version_id')
  })

  it('maps dataset list actions to real detail, browse, compare, governance and version-id flows', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    const actions = readPluginSource('components/DatasetRowActions.vue')
    expect(source).toContain('<DatasetRowActions')
    expect(source).toContain('@copy="copyLatestVersionId(item)"')
    expect(actions).toContain('mdi-dots-vertical')
    expect(source).toContain('function openCompare')
    expect(source).toContain('function openGovernance')
    expect(source).toContain('function copyLatestVersionId')
    expect(source).toContain('trainingEndpoints.projects.datasetVersions')
    expect(source).not.toContain('datasetVersionId')
  })

  it('validates a datasetVersionId deep link against the project-scoped submit options', () => {
    const source = readPluginSource('TrainingJobSubmit.vue')
    expect(source).toContain('resolveDatasetVersionPrefill')
    expect(source).toContain('route.query.datasetVersionId')
    expect(source).toContain('data-test="dataset-version-prefill-error"')
    expect(source).toContain('training_core.jobSubmit.datasets.prefillUnavailable')
    expect(source).toContain('data-test="reference-load-error"')
    expect(source).toContain('training_core.jobSubmit.errors.referenceLoadFailed')
    expect(source).toContain('async function retryReferences')
  })

  it('retains the identified table row until the collapse transition finishes', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    expect(source).toContain('item-value="id"')
    expect(source).toContain('toggleExpanded(item.id)')
    expect(source).toContain(':expanded="renderedExpandedIds"')
    expect(source).toContain('DatasetExpansionRegion')
    expect(source).toContain('visibleExpandedIds.includes(item.id)')
    expect(source).toContain('@collapsed="finishCollapse(item.id)"')
    expect(source).toContain(':inert="!expandedIds.includes(item.id)"')
    expect(source).toContain('@update:page="settleExpansion"')
    expect(source).toContain('@update:sort-by="settleExpansion"')
  })

  it('uses theme-aware cards for populated mobile dataset rows', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    expect(source).toContain('training-datasets__mobile-list')
    expect(source).toContain('training-datasets__mobile-card')
    expect(source).toContain('d-none d-md-block')
    expect(source).toContain('d-md-none')
    expect(source).toContain('function datasetEntryKey')
    expect(source).toContain('rgb(var(--v-theme-surface))')
    expect(source).not.toContain('item.id }}</button>')
  })

  it('keeps real timestamp filters and removes the requested activity sidebar', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    expect(source).toContain("training_core.datasetList.filters.recent")
    expect(source).toContain('function isWithinRecentWindow')
    expect(source).not.toContain('recentlyUpdatedDatasets')
    expect(source).not.toContain('training-datasets__activity')
    expect(source).toContain("training_core.datasetList.errors.load")
    expect(source).toContain('table-layout: fixed')
  })

  it('uses the full-width list after removing the activity sidebar', () => {
    const source = readPluginSource('TrainingDatasetList.vue')
    expect(source).not.toContain('minmax(220px, 260px)')
    expect(source).not.toContain('grid-column: 2')
    expect(source).not.toContain('training-datasets__activity')
    expect(source).toContain('const compactDesktop = ref(false)')
    expect(source).toContain('const tablePanel = ref<HTMLElement | null>(null)')
    expect(source).toContain('const tableWidth = tablePanel.value?.clientWidth ?? 0')
    expect(source).toContain('tableWidth > 0 && tableWidth < 950')
    expect(source).toContain('if (compactDesktop.value) return [...essential, ...actions]')
    expect(source).toContain('tablePanelObserver = new ResizeObserver(syncCompactDesktop)')
    expect(source).toContain('watch(tablePanel, () => { void nextTick(observeTablePanel) }, { flush: \'post\' })')
    expect(source).toContain('tablePanelObserver?.disconnect()')
    expect(source).toContain("'custom-datasets-table--compact': compactDesktop")
    expect(source).toContain('overflow-x: auto !important')
    expect(source).not.toContain('scrollbar-width: none')
    expect(source).toContain('min-width: 0 !important')
    expect(source).toContain('width: var(--dataset-actions-width, 184px) !important')
    expect(source).toContain("'--dataset-actions-width': canWrite ? '184px' : '128px'")
    expect(source).toContain('width: 42px !important')
    expect(source).toContain('rgba(var(--v-theme-on-surface), 0.12)')
    expect(source).not.toContain('rgba(var(--v-border-color), var(--sm-card-border-opacity))')
    expect(source).toContain('grid-template-columns: minmax(0, 1fr)')
  })

  it('implements the dataset resource explorer as a full page', () => {
    const source = readPluginSource('DatasetResourceExplorer.vue')
    expect(source).toContain('DatasetFileTree')
    expect(source).toContain('DatasetResourcePreviewPanel')
    expect(source).toContain('mobilePreviewOpen')
    expect(source).toContain('resource-preview-sheet')
    expect(source).toContain('<v-bottom-sheet')
    expect(source).toContain('location="bottom"')
    expect(source).toContain('v-if="isNarrowPhone"')
    expect(source).toContain('<v-navigation-drawer')
    expect(source).toContain('location="right"')
    expect(source).toContain('v-if="!isNarrowPhone"')
    expect(source).toContain('desktopPreviewOpen')
    expect(source).toContain('sm-bottom-sheet__surface')
    expect(source).toContain('sm-detail-panel__header')
    expect(source).toContain('sm-detail-panel__body')
    expect(source).toContain('resource-preview-sheet__actions')
    expect(source).toContain('resource-action-button--desktop')
    expect(source).toContain('sm-bottom-sheet')
    expect(source).toContain('trainingEndpoints.datasets.branches')
    expect(source).toContain('selectedBranchId')
    expect(source).toContain('onBranchChange')
    expect(source).toContain('versionItems')
    expect(source).toContain('@select-file="selectFile"')
    expect(source).toContain('selectedFile')
    expect(source).toContain('route.query.versionId')
    expect(source).toContain('route.query.branchId')
    expect(source).toContain('route.query.path')
    expect(source).toContain('syncQuery')
    expect(source).toContain('prefixForFilePath')
    expect(source).toContain('selectedFile.value = nextFile')
    expect(source).toContain('if (!nextFile)')
    expect(source).toContain('watch(() => route.query.versionId')
    expect(source).toContain('function selectBranchForVersion(versionId: string)')
    expect(source).toContain("import { sameUuid as sameId } from './utils/uuid.ts'")
    expect(source).toContain('function findBranch(branchId: string)')
    expect(source).toContain("sameId(String(branch.head_version_id || ''), versionId)")
    expect(source).toContain('selectBranchForVersion(preferredVersionId)')
    expect(source).toContain('selectBranchForVersion(nextVersionId)')
    expect(source).toContain('selectedVersionId.value = String(version.id)')
    expect(source).toContain('!sameId(nextBranchId, selectedBranchId.value)')
    expect(source).toContain('default_branch?.head_version_id')
    expect(source).toContain('resource-preview-drawer')
    expect(source).toContain('resource-file-table')
    expect(source).toContain('datasetResourceExplorer.table.indexedAt')
    expect(readPluginSource('components/DatasetResourcePreviewPanel.vue')).toContain('datasetResourceExplorer.metadata.sha256')
  })

  it('keeps immutable dataset versions read-only and routes browsing to the dedicated viewer', () => {
    const source = readPluginSource('components/DatasetVersions.vue')
    expect(source).toContain('function browseVersion')
    expect(source).toContain('function diffVersion')
    expect(source).toContain('`/plugins/training-core/datasets/${props.dataset.id}/resources`')
    expect(source).not.toContain('trainingEndpoints.datasets.deleteVersion')
    expect(source).not.toContain('mdi-delete')
  })

  it('uses a theme token for version tags in light and dark themes', () => {
    const source = readPluginSource('components/DatasetVersions.vue')
    expect(source).toContain('color="secondary"')
    expect(source).not.toContain('color="deep-purple"')
  })

  it('loads file previews through presigned S3 URLs instead of proxying blobs through Django', () => {
    const source = readPluginSource('components/DatasetFileViewer.vue')
    const proxy = readPluginSource('composables/s3PresignedProxy.ts')
    expect(source).toContain('proxyPresignedTarget(meta.presigned_url)')
    expect(proxy).toContain("const S3_PROXY_PREFIX = '/s3'")
    expect(proxy).toContain("const S3_SIGNED_HOST_HEADER = 'X-S3-Presigned-Host'")
    expect(source).toContain('downloadBlobFromS3')
    expect(source).toContain('downloadBlobWithRefresh')
    expect(source).toContain('fetchPresignedFileMeta')
    expect(source).toContain('shouldRefreshPresignedUrl')
    expect(source).toContain('sizeBytes?: number')
    expect(readPluginSource('components/DatasetResourcePreviewPanel.vue')).toContain(':size-bytes="file.size_bytes"')
    expect(source).toContain('XMLHttpRequest')
    expect(source).toContain('onBeforeUnmount(')
    expect(source).toContain('defineExpose({ doDownload, openInNewWindow, copyPath, canAccessFile, editableText, canEditText, textViewMode, setTextViewMode, copyTextContent, canCopyContent })')
    expect(source).not.toContain('fetch(url')
  })

  it('exposes branch-scoped upload, tags, and merge from the dataset detail page', () => {
    const source = readPluginSource('DatasetDetail.vue')
    expect(source).toContain('DatasetUploadDialog')
    expect(source).toContain(':branch-id="selectedBranchId"')
    expect(source).toContain('DatasetTagList')
    expect(source).toContain('DatasetMergeDialog')
    expect(source).toContain('@committed="onUploadCommitted"')
  })

  it('keeps P09 summary and file browsing bound to the selected branch head', () => {
    const detail = readPluginSource('DatasetDetail.vue')
    const selector = readPluginSource('components/DatasetBranchSelector.vue')
    expect(detail).toContain('@branches-loaded="onBranchesLoaded"')
    expect(detail).toContain('const selectedBranchHeadVersionId = computed(() =>')
    expect(detail).toContain('const selectedHeadVersion = findVersion(selectedBranchHeadVersionId.value)')
    expect(detail).toContain('return !selectedBranchId.value && !selectedBranch.value ? versions.value[0] || null : null')
    expect(detail).toContain('watch(selectedBranchId')
    expect(detail).toContain('await loadOverviewFiles()')
    expect(detail).toContain('if (datasetId.value !== targetDatasetId || selectedBranchId.value !== branchId) return')
    expect(selector).toContain("(e: 'branches-loaded', value: DatasetBranchItem[]): void")
    expect(selector).toContain("emit('branches-loaded', branches.value)")
  })

  it('aligns P09 governance with the top-level visual tabs and real version counts', () => {
    const detail = readPluginSource('DatasetDetail.vue')
    const history = readPluginSource('components/DatasetVersionHistory.vue')
    expect(detail).toContain("const governanceTabs = ['schema', 'profile', 'quality', 'slices'] as const")
    expect(detail).toContain('const governanceComponent = computed(() =>')
    expect(detail).toContain('const isGovernanceTab = computed(() =>')
    expect(detail).toContain('<v-window v-if="!isGovernanceTab" v-model="detailTab"')
    // 更新时间展示在版本历史组件里，详情页本身不再重复渲染。
    expect(history).toContain('formatDateTime(version.created_at)')
    expect(detail).toContain('.dataset-detail__tabs :deep(.v-tab)')
    expect(detail).toContain('training_core.datasetDetail.errors.versionsLoadFailed')
    expect(detail).toContain('latest_sample_count')
    expect(detail).toContain('formatSampleCount')
    expect(detail).toContain('datasetDetail.overview.totalSize')
    expect(detail).not.toContain('v-model="governanceTab"')
    expect(history).toContain('version.sample_count')
    expect(history).toContain('headers.sampleCount')
    expect(history).toContain('version-history__mobile-list')
    expect(history).toContain('error?: string')
  })

  it('reloads branch base-version choices when project id is resolved late', () => {
    const source = readPluginSource('components/DatasetBranchSelector.vue')
    expect(source).toContain('watch(() => props.projectId')
    expect(source).toContain('void loadBranches()')
    expect(source).toContain('trainingEndpoints.datasets.branches(props.datasetId)')
  })

  it('keeps the compare page usable on dataset-scoped routes', () => {
    const source = readPluginSource('DatasetCompare.vue')
    const diff = readPluginSource('components/DatasetVersionDiff.vue')
    expect(source).toContain('datasetProjectId')
    expect(source).toContain('effectiveProjectId')
    expect(source).toContain('trainingEndpoints.datasets.detail(datasetId.value)')
    expect(source).toContain(':project-id="effectiveProjectId"')
    expect(source).toContain(':initial-version-id="String(route.query.versionId || \'\')"')
    expect(diff).toContain('resolveDatasetVersionCompareSelection')
    expect(diff).toContain('fromVersionId.value = selection.baseVersionId')
    expect(diff).toContain('toVersionId.value = selection.compareVersionId')
  })

  it('uses a manual refresh state for async dataset file indexing', () => {
    const source = readPluginSource('components/DatasetFileTree.vue')
    expect(source).toContain('索引仍在后台生成')
    expect(source).toContain('function refresh()')
    expect(source).toContain('@click="refresh"')
    expect(source).not.toContain('setInterval')
  })

  it('unifies dataset detail hero, compact tabs, and consistent panel spacing across all tabs', () => {
    const detail = readPluginSource('DatasetDetail.vue')
    const configs = readPluginSource('components/DatasetConfigsPanel.vue')
    const versions = readPluginSource('components/DatasetVersions.vue')
    const branchesTags = readPluginSource('components/DatasetBranchesAndTagsPanel.vue')
    const filesBrowser = readPluginSource('components/DatasetRepoFilesBrowser.vue')
    const schema = readPluginSource('DatasetSchemaPanel.vue')
    const profile = readPluginSource('DatasetProfilePanel.vue')
    const quality = readPluginSource('DatasetQualityRules.vue')
    const slices = readPluginSource('DatasetSliceManager.vue')

    expect(detail).toContain('<section class="dataset-detail__hero">')
    expect(detail).toContain('min-width: 0 !important;')
    expect(detail).toContain('padding-inline: 10px !important;')
    expect(detail).toContain('dataset-detail__governance-empty')
    expect(detail).not.toContain('v-if="detailTab === \'versions\'" class="dataset-detail__section dataset-detail__versions-page">\n            <div class="dataset-detail__section-heading">')

    expect(configs).toContain('configs-panel__header')
    expect(configs).toContain('configs-panel__body')
    expect(configs).toContain('padding: 20px;')

    expect(versions).toContain('dataset-versions__header')
    expect(versions).toContain('border: 0 !important;')

    expect(branchesTags).toContain('refs-empty-wrap')
    expect(filesBrowser).toContain('repo-files__empty')
    expect(filesBrowser).toContain('repo-files__tree-scroll')

    for (const panel of [schema, profile, quality, slices]) {
      expect(panel).toContain('border: 0 !important;')
    }
  })
})
