<template>
  <v-container fluid class="training-reports pa-0">
    <div class="training-reports__breadcrumb text-caption text-medium-emphasis">
      {{ currentSnapshot?.experiment?.name
        ? t('training_core.reportWorkspace.breadcrumbWithExperiment', '训练项目 / {experiment} / 实验报告', { experiment: currentSnapshot.experiment.name })
        : t('training_core.reportWorkspace.breadcrumb', '训练项目 / 实验报告') }}
    </div>

    <header class="training-reports__header">
      <v-btn
        icon="mdi-arrow-left"
        variant="text"
        :aria-label="t('training_core.common.actions.back', '返回')"
        :title="t('training_core.common.actions.back', '返回')"
        @click="goBack"
      />
      <div class="training-reports__heading">
        <div class="training-reports__title-row">
          <h1>{{ t('training_core.reports.title', '实验报告') }}</h1>
          <v-chip v-if="currentReport" size="small" color="primary" variant="tonal">
            {{ t('training_core.reportWorkspace.generatedStatus', '已生成') }}
          </v-chip>
        </div>
        <p v-if="currentReport" class="training-reports__autosave">
          <i class="training-reports__autosave-dot" />
          {{ t('training_core.reportWorkspace.readOnlyLabel', '只读报告快照') }} · {{ formatTime(currentReport.updated_at || currentReport.created_at) }}
        </p>
      </div>
      <div class="training-reports__actions">
        <v-menu v-if="items.length > 1" location="bottom end">
          <template #activator="{ props: menuProps }">
            <v-btn v-bind="menuProps" variant="outlined" prepend-icon="mdi-file-multiple">
              {{ t('training_core.reportWorkspace.switchReport', '切换报告') }}
            </v-btn>
          </template>
          <v-list density="compact" class="training-reports__switch-list">
            <v-list-item
              v-for="item in items"
              :key="item.id"
              :active="item.id === currentReport?.id"
              @click="selectReport(item.id)"
            >
              <v-list-item-title>{{ item.title }}</v-list-item-title>
              <v-list-item-subtitle>{{ formatTime(item.created_at) }}</v-list-item-subtitle>
            </v-list-item>
          </v-list>
        </v-menu>
        <v-btn
          v-if="currentSnapshot"
          variant="outlined"
          prepend-icon="mdi-code-braces"
          :aria-label="t('training_core.reportWorkspace.rawAction', '查看原始 Markdown')"
          :title="t('training_core.reportWorkspace.rawAction', '查看原始 Markdown')"
          @click="scrollToSection('report-raw')"
        >
          {{ t('training_core.reportWorkspace.rawAction', '查看原始 Markdown') }}
        </v-btn>
        <v-btn
          v-if="currentSnapshot"
          tag="a"
          :href="downloadUrl"
          :download="downloadName"
          variant="outlined"
          prepend-icon="mdi-download"
          :aria-label="t('training_core.reportWorkspace.exportAction', '导出 Markdown')"
          :title="t('training_core.reportWorkspace.exportAction', '导出 Markdown')"
        >
          {{ t('training_core.reportWorkspace.exportAction', '导出 Markdown') }}
        </v-btn>
        <v-btn
          v-if="canWrite"
          variant="tonal"
          prepend-icon="mdi-file-plus"
          :aria-label="t('training_core.reports.generate', '生成报告')"
          :title="t('training_core.reports.generate', '生成报告')"
          @click="openGenerateDialog"
        >
          {{ t('training_core.reports.generate', '生成报告') }}
        </v-btn>
        <v-btn
          variant="text"
          icon="mdi-refresh"
          :loading="loading"
          :aria-label="t('training_core.common.actions.refresh', '刷新')"
          :title="t('training_core.common.actions.refresh', '刷新')"
          @click="load"
        />
        <v-btn
          v-if="canWrite && currentReport"
          variant="text"
          color="error"
          icon="mdi-delete-outline"
          :loading="deleting"
          :aria-label="t('training_core.reports.actions.delete', '删除报告')"
          :title="t('training_core.reports.actions.delete', '删除报告')"
          @click="deleteReport(currentReport)"
        />
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" class="training-reports__page-alert">
      {{ loadError }}
      <template #append>
        <v-btn variant="text" size="small" :loading="loading" @click="load">
          {{ t('training_core.common.actions.retry', '重试') }}
        </v-btn>
      </template>
    </v-alert>
    <v-alert v-if="selectedReportUnavailable" type="warning" variant="tonal" class="training-reports__page-alert">
      {{ t('training_core.reports.selectedUnavailable') }}
    </v-alert>

    <div v-if="loading && !currentReport" class="training-reports__loading">
      <v-progress-linear indeterminate color="primary" />
      <span>{{ t('training_core.common.loading', '加载中...') }}</span>
    </div>

    <section v-else-if="!loadError && items.length === 0" class="training-reports__empty">
      <StateIllustration name="no-experiment-reports" />
      <h2>{{ t('training_core.reportWorkspace.emptyTitle', '还没有实验报告') }}</h2>
      <p>{{ t('training_core.reportWorkspace.emptyDescription', '报告会从当前项目授权的实验、Run 和指标快照生成。') }}</p>
      <v-btn v-if="canWrite" color="primary" prepend-icon="mdi-file-plus" @click="openGenerateDialog">
        {{ t('training_core.reports.generate', '生成报告') }}
      </v-btn>
    </section>

    <section v-if="!loading && !loadError && items.length === 0" class="training-reports__empty-archive">
      <div class="training-reports__side-card-title">
        <h2>{{ t('training_core.archives.title', '实验归档') }}</h2>
        <v-btn icon="mdi-refresh" variant="text" size="x-small" :loading="archiveLoading" :aria-label="t('training_core.common.actions.refresh', '刷新')" @click="loadArchives" />
      </div>
      <v-alert v-if="archiveError" type="error" variant="tonal">
        {{ archiveError }}
        <template #append><v-btn variant="text" size="small" :loading="archiveLoading" @click="loadArchives">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
      </v-alert>
      <div v-else-if="archiveLoading" class="training-reports__side-empty">{{ t('training_core.common.loading', '加载中...') }}</div>
      <div v-else-if="archives.length > 0" class="training-reports__archive-list">
        <button v-for="archive in archives" :key="archive.id" type="button" class="training-reports__archive-item" @click="openArchive(archive)">
          <span>{{ formatSize(archive.bundle_size_bytes) }}</span>
          <small>{{ formatTime(archive.archived_at) }}</small>
        </button>
      </div>
      <p v-else class="training-reports__side-empty">{{ t('training_core.archives.empty', '暂无实验归档') }}</p>
      <v-pagination v-if="archivePages > 1" :model-value="archivePage" :length="archivePages"
        :total-visible="3" density="compact" :disabled="archiveLoading" @update:model-value="loadArchivePage" />
    </section>

    <section v-else-if="currentReport" class="training-reports__workspace">
      <nav class="training-reports__tabs" :aria-label="t('training_core.reportWorkspace.outline', '报告大纲')">
        <button
          v-for="section in reportSections"
          :key="section.id"
          type="button"
          :class="['training-reports__tab', { 'training-reports__tab--active': activeSection === section.id }]"
          @click="scrollToSection(section.id)"
        >
          {{ section.title }}
        </button>
      </nav>

      <div class="training-reports__workspace-grid">
        <aside class="training-reports__outline">
          <h2>{{ t('training_core.reportWorkspace.outline', '报告大纲') }}</h2>
          <button
            v-for="section in reportSections"
            :key="section.id"
            type="button"
            :class="['training-reports__outline-item', { 'training-reports__outline-item--active': activeSection === section.id }]"
            @click="scrollToSection(section.id)"
          >
            {{ section.title }}
          </button>
        </aside>

        <main class="training-reports__document">
          <v-alert v-if="reportDetailError" type="error" variant="tonal" class="ma-4">
            {{ reportDetailError }}
            <template #append>
              <v-btn variant="text" size="small" :loading="reportDetailLoading" @click="retryReport">
                {{ t('training_core.common.actions.retry', '重试') }}
              </v-btn>
            </template>
          </v-alert>
          <v-progress-linear v-else-if="reportDetailLoading" indeterminate color="primary" />
          <v-alert v-else-if="snapshotError" type="warning" variant="tonal" class="ma-4">
            {{ snapshotError }}
          </v-alert>
          <ExperimentReportContent v-else-if="currentSnapshot" :report="currentReport" :snapshot="currentSnapshot" />
        </main>

        <aside class="training-reports__sidebar">
          <section class="training-reports__side-card">
            <h2>{{ t('training_core.reportWorkspace.attributes', '报告属性') }}</h2>
            <dl class="training-reports__side-facts">
              <div>
                <dt>{{ t('training_core.reportWorkspace.reportTitle', '报告名称') }}</dt>
                <dd>{{ currentReport.title }}</dd>
              </div>
              <div>
                <dt>{{ t('training_core.reportWorkspace.status', '报告状态') }}</dt>
                <dd><span class="training-reports__status-chip">{{ t('training_core.reportWorkspace.generatedStatus', '已生成') }}</span></dd>
              </div>
              <div>
                <dt>{{ t('training_core.reportWorkspace.visibility', '可见范围') }}</dt>
                <dd>{{ t('training_core.reportWorkspace.projectMembers', '项目授权成员') }}</dd>
              </div>
            </dl>
          </section>

          <section class="training-reports__side-card">
            <div class="training-reports__side-card-title">
              <h2>{{ t('training_core.reportWorkspace.includedRuns', '包含运行') }}</h2>
              <span>{{ includedRuns.length }}</span>
            </div>
            <div v-if="includedRuns.length > 0" class="training-reports__run-list">
              <div v-for="run in includedRuns" :key="run.id" class="training-reports__run-item">
                <i class="training-reports__run-dot" :class="`training-reports__run-dot--${run.status}`" />
                <span class="training-reports__run-name">{{ formatRunDisplayName(run, t('training_core.runList.unnamed', '未命名记录')) }}</span>
                <span class="training-reports__run-status">{{ statusLabel(run.status) }}</span>
              </div>
            </div>
            <p v-else class="training-reports__side-empty">{{ t('training_core.reportWorkspace.noRuns', '没有保存 Run 对比。') }}</p>
          </section>

          <section class="training-reports__side-card">
            <div class="training-reports__side-card-title">
              <h2>{{ t('training_core.archives.title', '实验归档') }}</h2>
              <v-btn icon="mdi-refresh" variant="text" size="x-small" :loading="archiveLoading" :aria-label="t('training_core.common.actions.refresh', '刷新')" @click="loadArchives" />
            </div>
            <v-alert v-if="archiveError" type="error" variant="tonal" density="compact">
              {{ archiveError }}
              <template #append><v-btn variant="text" size="small" :loading="archiveLoading" @click="loadArchives">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
            </v-alert>
            <div v-else-if="archiveLoading" class="training-reports__side-empty">{{ t('training_core.common.loading', '加载中...') }}</div>
            <div v-else-if="archives.length > 0" class="training-reports__archive-list">
              <button v-for="archive in archives" :key="archive.id" type="button" class="training-reports__archive-item" @click="openArchive(archive)">
                <span>{{ formatSize(archive.bundle_size_bytes) }}</span>
                <small>{{ formatTime(archive.archived_at) }}</small>
              </button>
            </div>
            <p v-else class="training-reports__side-empty">{{ t('training_core.archives.empty', '暂无实验归档') }}</p>
            <v-pagination v-if="archivePages > 1" :model-value="archivePage" :length="archivePages"
              :total-visible="3" density="compact" :disabled="archiveLoading" @update:model-value="loadArchivePage" />
          </section>
        </aside>
      </div>
    </section>

    <v-dialog v-model="showArchive" max-width="720">
      <v-card>
        <v-card-title class="d-flex align-center">
          {{ t('training_core.archives.detailTitle', '归档详情') }}
          <v-spacer />
          <v-btn icon="mdi-close" variant="text" :aria-label="t('training_core.common.actions.close', '关闭')" @click="showArchive = false" />
        </v-card-title>
        <v-card-text>
          <v-alert v-if="archiveDetailError" type="error" variant="tonal">
            {{ archiveDetailError }}
            <template #append><v-btn variant="text" size="small" :loading="archiveDetailLoading" @click="retryArchive">{{ t('training_core.common.actions.retry', '重试') }}</v-btn></template>
          </v-alert>
          <v-progress-linear v-else-if="archiveDetailLoading" indeterminate color="primary" />
          <dl v-else-if="currentArchive" class="training-reports__archive-detail">
            <div><dt>{{ t('training_core.archives.status', '归档状态') }}</dt><dd>{{ t('training_core.archives.completed', '已完成') }}</dd></div>
            <div><dt>{{ t('training_core.archives.size', '大小') }}</dt><dd>{{ formatSize(currentArchive.bundle_size_bytes) }}</dd></div>
            <div><dt>{{ t('training_core.archives.archivedAt', '归档时间') }}</dt><dd>{{ formatTime(currentArchive.archived_at) }}</dd></div>
            <div><dt>{{ t('training_core.reportWorkspace.checksum', '校验摘要') }}</dt><dd>{{ shortChecksum(currentArchive.bundle_sha256) }}</dd></div>
          </dl>
          <p v-else class="text-medium-emphasis">{{ t('training_core.archives.detailEmpty', '归档暂无可显示内容') }}</p>
        </v-card-text>
      </v-card>
    </v-dialog>

    <ReportGenerateDialog
      v-if="canWrite"
      v-model="showGenerate"
      v-model:form="genForm"
      v-model:selected-run-ids="selectedRunIds"
      :run-options="runOptions"
      :max-point-errors="maxPointErrors"
      :generating="generating"
      :generate-error="generateError"
      :runs-error="runsError"
      :runs-loading="runsLoading"
      :has-more-runs="hasMoreRuns"
      @load-runs="loadRuns(true)"
      @submit="generate"
    />
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { formatDistinctRunDisplayName, formatRunDisplayName } from './utils/runTracking.ts'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ExperimentReportContent from './components/ExperimentReportContent.vue'
import ReportGenerateDialog from './components/ReportGenerateDialog.vue'
import type { ReportGenerateForm } from './types/experimentReports.ts'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingDetailSelection } from './composables/useTrainingDetailSelection.ts'
import { useReportExport } from './composables/useReportExport.ts'
import { loadReportCatalog } from './composables/loadReportCatalog.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import {
  parseArchiveListResponse,
  mergeReportRuns,
  type ReportRun,
  parseReportRecord,
  parseReportSnapshot,
  type ExperimentArchiveRecord,
  type ExperimentReportRecord,
  type ReportSnapshot,
} from './utils/experimentReport.ts'

import { sameUuid } from './utils/uuid.ts'

interface ReportSection {
  id: string
  title: string
}

const props = defineProps<{ projectId: string }>()
const route = useRoute()
const router = useRouter()
const { apiCall, confirm, hasPermission } = useTrainingApi()
const { t } = useTrainingI18n()

const loading = ref(false)
const items = ref<ExperimentReportRecord[]>([])
const reportSelection = useTrainingDetailSelection('reportId', computed(() => items.value.map(item => item.id)))
const currentReport = ref<ExperimentReportRecord | null>(null)
const currentSnapshot = ref<ReportSnapshot | null>(null)
const { downloadUrl, downloadName } = useReportExport(computed(() => currentSnapshot.value && currentReport.value
  ? { title: currentReport.value.title, markdown: currentSnapshot.value.markdown } : null))
const loadError = ref('')
const selectedReportUnavailable = computed(() => !loading.value && !loadError.value
  && route.query.reportId !== undefined && !reportSelection.selectedId.value)
const reportDetailLoading = ref(false)
const reportDetailError = ref('')
const snapshotError = ref('')
const deleting = ref(false)
const activeSection = ref('report-summary')
const archiveLoading = ref(false)
const archivePage = ref(1)
const archivePages = ref(0)
const archives = ref<ExperimentArchiveRecord[]>([])
const archiveError = ref('')
const currentArchive = ref<ExperimentArchiveRecord | null>(null)
const showArchive = ref(false)
const archiveDetailLoading = ref(false)
const archiveDetailError = ref('')
const runsLoading = ref(false)
const runsPage = ref(0)
const hasMoreRuns = ref(false)
const runsError = ref('')
const availableRuns = ref<ReportRun[]>([])
const selectedRunIds = ref<string[]>([])
const showGenerate = ref(false)
const generating = ref(false)
const generateError = ref('')
const canWrite = computed(() => hasPermission('plugin.training-core.report.write'))
const experimentId = computed(() => {
  const value = route.query.experiment_id
  return typeof value === 'string' ? value : ''
})

const genForm = ref<ReportGenerateForm>({ title: '', metric_names_text: '', max_points: 200 })
const maxPointErrors = computed(() => Number.isInteger(genForm.value.max_points)
  && genForm.value.max_points >= 1 && genForm.value.max_points <= 200
  ? [] : [t('training_core.reports.maxPointsInvalid')])
let generationKey = ''
let generationSignature = ''
const reportSections = computed<ReportSection[]>(() => [
  { id: 'report-summary', title: t('training_core.reportWorkspace.sections.summary', '摘要') },
  { id: 'report-experiment', title: t('training_core.reportWorkspace.sections.experiment', '实验信息') },
  { id: 'report-comparison', title: t('training_core.reportWorkspace.sections.comparison', '运行对比') },
  { id: 'report-charts', title: t('training_core.reportWorkspace.sections.charts', '训练曲线') },
  { id: 'report-parameters', title: t('training_core.reportWorkspace.sections.parameters', '参数与标签') },
  { id: 'report-conclusion', title: t('training_core.reportWorkspace.sections.result', '结果摘要') },
  { id: 'report-raw', title: t('training_core.reportWorkspace.sections.raw', '原始内容') },
])
const includedRuns = computed(() => currentSnapshot.value?.comparison?.runs ?? [])
const runOptions = computed(() => availableRuns.value.map(run => ({
  title: formatDistinctRunDisplayName(run, availableRuns.value, t('training_core.runList.unnamed', '未命名记录')),
  value: run.id,
  subtitle: `${statusLabel(run.status)} · ${run.framework || '-'}`,
})))

let reportListRequestSerial = 0
let reportDetailRequestSerial = 0
async function load(): Promise<void> {
  const requestSerial = ++reportListRequestSerial
  loading.value = true
  loadError.value = ''
  reportDetailError.value = ''
  try {
    const catalog = await loadReportCatalog(apiCall, props.projectId, experimentId.value)
    if (requestSerial !== reportListRequestSerial) return
    items.value = catalog
    const preferredId = reportSelection.selectedId.value || (currentReport.value && items.value.some(item => item.id === currentReport.value?.id)
      ? currentReport.value.id
      : items.value[0]?.id)
    if (preferredId) await selectReport(preferredId, false)
    else {
      currentReport.value = null
      currentSnapshot.value = null
      snapshotError.value = ''
    }
  } catch {
    if (requestSerial !== reportListRequestSerial) return
    ++reportDetailRequestSerial
    items.value = []
    currentReport.value = null
    currentSnapshot.value = null
    loadError.value = t('training_core.reports.errors.loadFailed', '无法加载实验报告，请稍后重试')
  } finally {
    if (requestSerial === reportListRequestSerial) loading.value = false
  }
  if (requestSerial === reportListRequestSerial) await Promise.all([loadRuns(), loadArchives()])
}

async function selectReport(reportId: string, recordNavigation = true): Promise<void> {
  const report = items.value.find(item => item.id === reportId)
  if (!report) return
  if (recordNavigation && reportSelection.selectedId.value !== reportId) {
    await reportSelection.select(reportId)
    return
  }
  currentReport.value = report
  reportDetailError.value = ''
  snapshotError.value = ''
  currentSnapshot.value = null
  await loadReportDetail(report.id)
}

async function loadReportDetail(reportId: string): Promise<void> {
  const requestSerial = ++reportDetailRequestSerial
  reportDetailLoading.value = true
  reportDetailError.value = ''
  snapshotError.value = ''
  try {
    const response = await apiCall<unknown>(c => c.get<unknown>(trainingEndpoints.reports.detail(props.projectId, reportId)), { silent: true })
    if (requestSerial !== reportDetailRequestSerial || currentReport.value?.id !== reportId) return
    const report = parseReportRecord(response)
    if (report.id !== reportId) throw new Error('Report identity mismatch')
    currentReport.value = report
    items.value = items.value.map(item => item.id === report.id ? report : item)
    try {
      currentSnapshot.value = parseReportSnapshot(report.snapshot)
    } catch {
      currentSnapshot.value = null
      snapshotError.value = t('training_core.reportWorkspace.snapshotInvalid', '报告快照结构无法解析，请查看原始接口内容或稍后重试。')
    }
  } catch {
    if (requestSerial !== reportDetailRequestSerial) return
    currentSnapshot.value = null
    reportDetailError.value = t('training_core.reports.errors.detailLoadFailed', '无法加载报告内容，请重试')
  } finally {
    if (requestSerial === reportDetailRequestSerial) reportDetailLoading.value = false
  }
}

async function retryReport(): Promise<void> {
  if (currentReport.value) await loadReportDetail(currentReport.value.id)
}

let reportRunsRequestSerial = 0
async function loadRuns(append = false): Promise<void> {
  if (append && runsLoading.value) return
  const page = append ? runsPage.value + 1 : 1
  const requestSerial = ++reportRunsRequestSerial
  runsLoading.value = true
  runsError.value = ''
  try {
    const response = await apiCall<unknown>(c => c.get<unknown>(trainingEndpoints.tracking.runs(props.projectId, {
      limit: 200, offset: (page - 1) * 200, experiment_id: experimentId.value || undefined,
    })), { silent: true })
    if (requestSerial !== reportRunsRequestSerial) return
    if (!isRecord(response) || !Array.isArray(response.list)) throw new Error('Training run list response unavailable')
    availableRuns.value = mergeReportRuns(append ? availableRuns.value : [], response.list, experimentId.value)
    runsPage.value = page
    hasMoreRuns.value = typeof response.maxPage === 'number' && response.maxPage > page
  } catch {
    if (requestSerial !== reportRunsRequestSerial) return
    if (!append) {
      availableRuns.value = []
      runsPage.value = 0
      hasMoreRuns.value = false
    }
    runsError.value = t('training_core.reports.errors.runsLoadFailed', '无法加载可对比的运行，请稍后重试')
  } finally {
    if (requestSerial === reportRunsRequestSerial) runsLoading.value = false
  }
}

let reportArchivesRequestSerial = 0
let archiveDetailSerial = 0
let reportScope = 0
function loadArchives(): Promise<void> {
  return loadArchivePage(1)
}

async function loadArchivePage(page: number): Promise<void> {
  const requestSerial = ++reportArchivesRequestSerial
  const projectId = props.projectId
  archiveLoading.value = true
  archiveError.value = ''
  try {
    const response = await apiCall<unknown>(c => c.get<unknown>(
      trainingEndpoints.archives.list(projectId, { page, pageSize: 50 }),
    ), { silent: true })
    if (requestSerial !== reportArchivesRequestSerial) return
    const rows = parseArchiveListResponse(response)
    if (!isRecord(response) || rows.some(row => !sameUuid(row.project_id, projectId))) throw new Error('Invalid archive list')
    const pages = response.maxPage ?? (rows.length ? 1 : 0)
    if (typeof pages !== 'number' || !Number.isSafeInteger(pages) || pages < 0) throw new Error('Invalid archive pagination')
    if (page > 1 && page > pages) return await loadArchivePage(Math.max(1, pages))
    if (response.currentPage !== undefined && response.currentPage !== page) throw new Error('Unexpected archive page')
    archives.value = rows
    archivePage.value = page
    archivePages.value = pages
  } catch {
    if (requestSerial !== reportArchivesRequestSerial) return
    archives.value = []
    archiveError.value = t('training_core.archives.errors.loadFailed', '无法加载实验归档，请稍后重试')
  } finally {
    if (requestSerial === reportArchivesRequestSerial) archiveLoading.value = false
  }
}

async function openArchive(archive: ExperimentArchiveRecord): Promise<void> {
  currentArchive.value = archive
  archiveDetailError.value = ''
  showArchive.value = true
  await loadArchiveDetail(archive.id)
}

async function loadArchiveDetail(archiveId: string): Promise<void> {
  const serial = ++archiveDetailSerial
  archiveDetailLoading.value = true
  archiveDetailError.value = ''
  try {
    const response = await apiCall<unknown>(c => c.get<unknown>(trainingEndpoints.archives.detail(archiveId)), { silent: true })
    if (serial !== archiveDetailSerial || !showArchive.value) return
    const parsed = parseArchiveListResponse({ list: [response] })[0]
    if (!parsed || !sameUuid(parsed.id, archiveId) || !sameUuid(parsed.project_id, props.projectId)) throw new Error('Invalid archive')
    currentArchive.value = parsed
  } catch {
    if (serial !== archiveDetailSerial) return
    archiveDetailError.value = t('training_core.archives.errors.detailLoadFailed', '无法加载归档详情，请重试')
  } finally {
    if (serial === archiveDetailSerial) archiveDetailLoading.value = false
  }
}

async function retryArchive(): Promise<void> {
  if (currentArchive.value) await loadArchiveDetail(currentArchive.value.id)
}

async function deleteReport(report: ExperimentReportRecord): Promise<void> {
  if (!canWrite.value || deleting.value) return
  const scope = reportScope
  const approved = await confirm(
    t('training_core.reports.confirmDeleteTitle', '删除实验报告'),
    t('training_core.reports.confirmDelete', '删除后报告内容将无法恢复，是否继续？'),
    'warning',
  )
  if (!approved || scope !== reportScope || deleting.value || !canWrite.value) return
  deleting.value = true
  try {
    const result = await apiCall<unknown>(c => c.post(trainingEndpoints.reports.delete(props.projectId, report.id), {}))
    if (scope !== reportScope) return
    if (!isRecord(result) || result.deleted !== true) throw new Error('Report deletion failed')
    if (reportSelection.selectedId.value === report.id) await reportSelection.close()
    if (scope === reportScope) await load()
  } catch {
    if (scope !== reportScope) return
    loadError.value = t('training_core.reports.errors.deleteFailed', '删除报告失败，请重试')
  } finally {
    if (scope === reportScope) deleting.value = false
  }
}

function openGenerateDialog(): void {
  generateError.value = ''
  generationKey = ''
  generationSignature = ''
  showGenerate.value = true
}

async function generate(): Promise<void> {
  if (!canWrite.value || generating.value || !genForm.value.title.trim() || maxPointErrors.value.length > 0) return
  const scope = reportScope
  generating.value = true
  generateError.value = ''
  try {
    const metricNames = genForm.value.metric_names_text.split(',').map(value => value.trim()).filter(Boolean)
    const payload = {
      title: genForm.value.title.trim(),
      experiment_id: experimentId.value || undefined,
      run_ids: selectedRunIds.value.length > 0 ? selectedRunIds.value : undefined,
      metric_names: metricNames.length > 0 ? metricNames : undefined,
      max_points: genForm.value.max_points,
    }
    const signature = JSON.stringify(payload)
    if (!generationKey || signature !== generationSignature) {
      generationKey = createIdempotencyKey()
      generationSignature = signature
    }
    const response = await apiCall<unknown>(c => c.post(
      trainingEndpoints.reports.generate(props.projectId),
      payload,
      { headers: { 'Idempotency-Key': generationKey } },
    ))
    if (scope !== reportScope) return
    const created = parseReportRecord(response)
    showGenerate.value = false
    genForm.value = { title: '', metric_names_text: '', max_points: 200 }
    selectedRunIds.value = []
    await load()
    if (scope === reportScope && items.value.some(item => item.id === created.id)) await selectReport(created.id)
  } catch {
    if (scope !== reportScope) return
    generateError.value = t('training_core.reports.errors.generateFailed', '生成报告失败，请重试')
  } finally {
    if (scope === reportScope) generating.value = false
  }
}

function scrollToSection(sectionId: string): void {
  activeSection.value = sectionId
  document.getElementById(sectionId)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

const { goBack: navigateBack } = useTrainingPageBack({
  fallback: () => props.projectId
    ? `/plugins/training-core/projects/${props.projectId}`
    : '/plugins/training-core/projects',
})

function goBack(): void {
  void navigateBack()
}

function formatSize(bytes: number): string {
  if (!bytes) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1048576).toFixed(1)} MB`
}

function formatTime(value?: string | null): string {
  if (!value) return '—'
  return new Date(value).toLocaleString()
}

function shortChecksum(value: string): string {
  return value.length > 18 ? `${value.slice(0, 10)}…${value.slice(-8)}` : value
}

function statusLabel(status: string): string {
  const known: Record<string, { key: string; fallback: string }> = {
    running: { key: 'running', fallback: '运行中' },
    finished: { key: 'finished', fallback: '已完成' },
    completed: { key: 'completed', fallback: '已完成' },
    failed: { key: 'failed', fallback: '失败' },
    cancelled: { key: 'cancelled', fallback: '已取消' },
    killed: { key: 'killed', fallback: '已终止' },
  }
  const entry = known[status]
  return entry ? t(`training_core.runList.statuses.${entry.key}`, entry.fallback) : t('training_core.runList.statuses.unknown', '未知状态')
}

function createIdempotencyKey(): string {
  return `training-report-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

watch(() => route.query.reportId, () => {
  const selectedId = reportSelection.selectedId.value || items.value[0]?.id
  if (selectedId && currentReport.value?.id !== selectedId) void selectReport(selectedId, false)
})
watch([() => props.projectId, experimentId], () => {
  ++reportDetailRequestSerial
  ++reportRunsRequestSerial
  ++reportArchivesRequestSerial
  ++archiveDetailSerial
  ++reportScope
  generating.value = false
  deleting.value = false
  archiveDetailLoading.value = false
  items.value = []
  currentReport.value = null
  currentSnapshot.value = null
  archives.value = []
  archivePage.value = 1
  archivePages.value = 0
  availableRuns.value = []
  runsPage.value = 0
  hasMoreRuns.value = false
  runsLoading.value = false
  runsError.value = ''
  currentArchive.value = null
  showArchive.value = false
  showGenerate.value = false
  generationKey = ''
  generationSignature = ''
  selectedRunIds.value = []
  genForm.value = { title: '', metric_names_text: '', max_points: 200 }
  void load()
}, { flush: 'sync' })
onBeforeUnmount(() => { ++reportScope; ++archiveDetailSerial; ++reportListRequestSerial; ++reportDetailRequestSerial; ++reportRunsRequestSerial; ++reportArchivesRequestSerial })
onMounted(load)
</script>

<style scoped>
.training-reports {
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
}

.training-reports :deep(.v-btn) { text-transform: none; }



:deep(.v-card),
:deep(.v-dialog .v-card),
:deep(.v-alert) {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-reports__breadcrumb { margin: 4px 0 10px; }

.training-reports__header {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 10px;
  min-width: 0;
  margin-bottom: 20px;
}

/* heading 以内容宽度为 flex-basis：操作按钮单行放不下时整体换到下一行，
   避免在中等视口（英文按钮文案较长）把标题挤成单字竖排。 */
.training-reports__heading { min-width: 0; flex: 1 1 auto; }

.training-reports__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.training-reports__title-row h1 {
  margin: 0;
  overflow-wrap: anywhere;
  font-size: clamp(1.35rem, 2.1vw, 1.8rem);
  line-height: 1.3;
}

.training-reports__autosave {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 6px 0 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
}

.training-reports__autosave-dot {
  width: 8px;
  height: 8px;
  border: 2px solid rgb(var(--v-theme-success));
  border-radius: 50%;
}

.training-reports__actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
}

/* 列表最多 200 条（REPORT_LIST_MAX_LIMIT）：菜单限高滚动，避免长列表撑破视口。 */
.training-reports__switch-list { min-width: 260px; max-height: min(420px, 60vh); overflow-y: auto; }
.training-reports__page-alert { margin-bottom: 16px; }

.training-reports__loading,
.training-reports__empty,
.training-reports__empty-archive {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 320px;
  gap: 12px;
  padding: 32px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .12));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  text-align: center;
}

.training-reports__empty-archive {
  align-items: stretch;
  justify-content: flex-start;
  min-height: 0;
  margin-top: 12px;
  padding: 16px;
  text-align: left;
}

.training-reports__empty-archive h2 {
  margin: 0;
  font-size: 14px;
}

.training-reports__loading .v-progress-linear { width: min(340px, 100%); }
.training-reports__empty h2 { margin: 0; font-size: 1.1rem; }
.training-reports__empty p { max-width: 420px; margin: 0 0 6px; color: rgb(var(--v-theme-on-surface-variant)); font-size: 13px; }
.training-reports__workspace { min-width: 0; }
.training-reports__tabs { display: none; }

.training-reports__workspace-grid {
  display: grid;
  grid-template-columns: 164px minmax(0, 1fr) 270px;
  align-items: start;
  gap: 12px;
}

.training-reports__outline,
.training-reports__document,
.training-reports__side-card {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .12));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}

.training-reports__outline { position: sticky; top: 16px; padding: 16px 0; }
.training-reports__outline h2,
.training-reports__side-card h2 { margin: 0; padding: 0 14px 10px; font-size: 13px; }

.training-reports__outline-item,
.training-reports__tab {
  display: block;
  width: 100%;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  font: inherit;
  text-align: left;
}

.training-reports__outline-item { padding: 9px 14px 9px 18px; border-left: 3px solid transparent; color: rgb(var(--v-theme-on-surface-variant)); font-size: 12px; }
.training-reports__outline-item:hover,
.training-reports__outline-item--active { border-left-color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .08); color: rgb(var(--v-theme-primary)); }
.training-reports__document { min-width: 0; overflow: hidden; }
.training-reports__sidebar { display: grid; gap: 12px; min-width: 0; }
.training-reports__side-card { padding: 14px; }
.training-reports__side-card h2 { padding: 0; font-size: 14px; }

.training-reports__side-card-title { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.training-reports__side-card-title h2 { margin: 0; }
.training-reports__side-card-title > span { color: rgb(var(--v-theme-on-surface-variant)); font-size: 12px; }
.training-reports__side-facts { display: grid; gap: 12px; margin: 0; }
.training-reports__side-facts dt { color: rgb(var(--v-theme-on-surface-variant)); font-size: 11px; }
.training-reports__side-facts dd { margin: 4px 0 0; overflow-wrap: anywhere; font-size: 13px; }
.training-reports__status-chip { display: inline-block; padding: 3px 7px; border-radius: 5px; background: rgba(var(--v-theme-primary), .12); color: rgb(var(--v-theme-primary)); font-size: 11px; }
.training-reports__run-list,
.training-reports__archive-list { display: grid; gap: 8px; }

.training-reports__run-item { display: grid; grid-template-columns: 8px minmax(0, 1fr) auto; align-items: center; gap: 7px; min-width: 0; font-size: 12px; }
.training-reports__run-dot { width: 7px; height: 7px; border-radius: 50%; background: rgb(var(--v-theme-on-surface-variant)); }
.training-reports__run-dot--running { background: rgb(var(--v-theme-primary)); }
.training-reports__run-dot--finished,
.training-reports__run-dot--completed { background: rgb(var(--v-theme-success)); }
.training-reports__run-dot--failed,
.training-reports__run-dot--killed { background: rgb(var(--v-theme-error)); }
.training-reports__run-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-reports__run-status { color: rgb(var(--v-theme-on-surface-variant)); font-size: 11px; }
.training-reports__side-empty { margin: 0; color: rgb(var(--v-theme-on-surface-variant)); font-size: 12px; line-height: 1.6; }

.training-reports__archive-item { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 7px 8px; border: 1px solid rgba(var(--v-border-color), .15); border-radius: 6px; background: transparent; color: rgb(var(--v-theme-primary)); cursor: pointer; font: inherit; text-align: left; }
.training-reports__archive-item:hover { background: rgba(var(--v-theme-primary), .06); }
.training-reports__archive-item small { color: rgb(var(--v-theme-on-surface-variant)); font-size: 10px; }
.training-reports__archive-detail { display: grid; gap: 12px; margin: 0; }
.training-reports__archive-detail div { display: flex; justify-content: space-between; gap: 16px; padding-bottom: 8px; border-bottom: 1px solid rgba(var(--v-border-color), .12); }
.training-reports__archive-detail div:last-child { border-bottom: 0; }
.training-reports__archive-detail dt { color: rgb(var(--v-theme-on-surface-variant)); }
.training-reports__archive-detail dd { margin: 0; overflow-wrap: anywhere; text-align: right; }

@media (max-width: 1100px) {
  .training-reports__workspace-grid { grid-template-columns: minmax(0, 1fr); }
  .training-reports__outline { display: none; }
  .training-reports__tabs { display: flex; overflow-x: auto; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .12)); border-bottom: 0; border-radius: var(--sm-radius, 8px) var(--sm-radius, 8px) 0 0; background: rgb(var(--v-theme-surface)); }
  .training-reports__tab { width: auto; min-width: max-content; padding: 12px 18px; border-bottom: 2px solid transparent; color: rgb(var(--v-theme-on-surface-variant)); font-size: 13px; text-align: center; }
  .training-reports__tab--active { border-bottom-color: rgb(var(--v-theme-primary)); color: rgb(var(--v-theme-primary)); }
  .training-reports__document { border-radius: 0 0 var(--sm-radius, 8px) var(--sm-radius, 8px); }
  .training-reports__sidebar { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}

@media (max-width: 767px) {
  .training-reports__breadcrumb { display: none; }
  .training-reports__header { flex-wrap: wrap; gap: 4px 8px; margin-bottom: 12px; }
  .training-reports__header > .v-btn:first-child { margin-left: -10px; }
  .training-reports__heading { flex: 1 1 calc(100% - 48px); }
  .training-reports__actions { flex: 0 0 100%; width: 100%; justify-content: flex-end; }
  .training-reports__actions .v-btn:not(.v-btn--icon) { padding-inline: 10px; }
  .training-reports__title-row h1 { font-size: 1.35rem; }
  .training-reports__sidebar { grid-template-columns: 1fr; }
  .training-reports__tabs { margin-inline: -4px; }
  .training-reports__tab { padding-inline: 14px; }
}
</style>
