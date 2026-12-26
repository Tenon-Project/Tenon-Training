import { frontendPath } from '@plugin-test-paths'
import { describe, expect, it } from 'vitest'
import fs from 'node:fs'

const sourcePath = frontendPath(__dirname, 'TrainingExperimentDetail.vue')

function source(): string {
  return fs.readFileSync(sourcePath, 'utf8')
}

describe('TrainingExperimentDetail visual and contract wiring', () => {
  it('keeps the experiment workbench organised into real overview, jobs, tracking, and reports surfaces', () => {
    const component = source()

    expect(component).toContain("const activeTab = ref<'overview' | 'jobs' | 'tracking' | 'reports'>('overview')")
    expect(component).toContain('activeTab === \'overview\'')
    expect(component).toContain('activeTab === \'jobs\'')
    expect(component).toContain('activeTab === \'tracking\'')
    expect(component).toContain('activeTab === \'reports\'')
  })

  it('derives overview counts and activity from loaded jobs instead of fixture-only UI data', () => {
    const component = source()

    expect(component).toContain('const overviewMetrics = computed<OverviewMetric[]>')
    expect(component).toContain('const recentJobs = computed(() => [...jobs.value]')
    expect(component).toContain('function jobTimestamp')
    expect(component).toContain('function formatGpuSummary')
    expect(component).toContain('return gpuSummary(item.assigned_gpus, item.gpu_request,')
    expect(component).not.toContain('jobs.value.slice(0, 4)')
    expect(component).not.toContain('mockJobs')
    expect(component).not.toContain('fixtureJobs')
    expect(component).toContain("const activeJobStates = new Set(['queued', 'allocating', 'dispatching', 'running'])")
  })

  it('shows each task state consistently with the detail badge', () => {
    const component = source()

    expect(component).toContain("label: t('training_core.jobStates.allocating', '分配资源中')")
    expect(component).toContain("label: t('training_core.jobStates.dispatching', '派发中')")
    expect(component).toContain("label: t('training_core.jobStates.cancelled', '已取消')")
    expect(component).not.toContain("label: t('training_core.experimentDetail.status.running', '进行中')")
  })

  it('renders the readable resource labels the jobs endpoint already returns', () => {
    const component = source()

    const types = fs.readFileSync(frontendPath(__dirname, 'types/experimentDetail.ts'), 'utf8')
    expect(types).toContain('env_preset_version_label: string | null')
    expect(types).toContain('dataset_version_labels: Array<string | null>')
    expect(component).toContain('const labels = parseJobResourceLabels(item)')
    expect(component).toContain('if (labels.envLabel) return labels.envLabel')
    expect(component).toContain('if (labels.datasetLabels.length) return joinDatasetLabels(labels.datasetLabels)')
    // 概览表按「标签优先、占位回退」取值，不再只传 id 触发占位文案
    expect(component).toContain("formatConfiguredResource(item, 'env')")
    expect(component).toContain("formatConfiguredResource(item, 'dataset')")
    expect(component).not.toContain("formatConfiguredResource(item.env_preset_version_id, 'env')")
    expect(component).not.toContain("formatConfiguredResource(item.dataset_version_ids, 'dataset')")
  })

  it('surfaces the failure-diagnosis availability the jobs endpoint projects', () => {
    const component = source()

    expect(component).toContain("import { parseJobDiagnosis, type JobDiagnosisSummary } from './composables/jobDiagnosis.ts'")
    expect(component).toContain('function jobDiagnosis(item: TrainingJobListItem): JobDiagnosisSummary')
    expect(component).toContain('function diagnosisHint(item: TrainingJobListItem): string')
    expect(component).toContain("t('training_core.experimentDetail.overview.diagnosisAvailable', '诊断可用')")
    expect(component).toContain("t('training_core.experimentDetail.overview.diagnosisAvailableCount', '诊断可用 · {count} 项', { count: diagnosis.count })")
    // 只在后端声明可用时渲染入口，且提示文案不自行推断级别
    expect(component).toContain('v-if="jobDiagnosis(item).available"')
    expect(component).toContain('training-experiment-detail__diagnosis-hint')
    expect(component).toContain('ExperimentJobCard')
    expect(component).toContain('data-test="experiment-diagnosis-mobile"')
    expect(component).toContain('data-test="experiment-diagnosis-desktop"')
    expect(component).toContain("query: { tab: 'timeline' }")
  })

  it('keeps real navigation and destructive-action contracts intact', () => {
    const component = source()

    const analysis = fs.readFileSync(frontendPath(__dirname, 'composables/useExperimentAnalysis.ts'), 'utf8')
    expect(analysis).toContain('trainingEndpoints.experiments.analysis')
    expect(component).toContain('useExperimentJobArchive')
    expect(component).toContain('function goRunTracking')
    expect(component).toContain('function goReports')
    expect(component).toContain('await confirm(')
    expect(component).toContain('training_core.experimentDetail.actions.openRunTracking')
  })

  it('does not load or present job-only surfaces to an experiment-only reader', () => {
    const component = source()

    expect(component).toContain('<v-tab v-if="canReadJobs" value="jobs">')
    expect(component).toContain('<v-tab v-if="canReadTracking" value="tracking">')
    expect(component).toContain('<v-tab v-if="canReadReports" value="reports">')
    expect(component).toContain("const canReadJobs = computed(() => hasPermission('plugin.training-core.job.read'))")
    expect(component).toContain("const canReadTracking = computed(() => hasPermission('plugin.training-core.tracking.read'))")
    expect(component).toContain("const canReadReports = computed(() => hasPermission('plugin.training-core.report.read'))")
    const catalog = fs.readFileSync(frontendPath(__dirname, 'composables/useExperimentCatalog.ts'), 'utf8')
    expect(catalog).toContain('const jobsRequest = readable ? readJobs')
    expect(component).toContain('useExperimentAnalysis')
    expect(component).toContain('v-else-if="analysisError"')
    expect(component).toContain('training_core.experimentDetail.overview.jobReadUnavailable')
    expect(component).toContain('training_core.experimentDetail.analysis.jobReadUnavailable')
  })

  it('renders project breadcrumbs and source chips only from the experiment/project contracts', () => {
    const component = source()

    const catalog = fs.readFileSync(frontendPath(__dirname, 'composables/useExperimentCatalog.ts'), 'utf8')
    expect(catalog).toContain('trainingEndpoints.projects.detail(detail.project_id)')
    expect(component).toContain('training_core.experimentDetail.breadcrumbs.projects')
    expect(component).toContain('const sourceMetadata = computed<ExperimentSourceMetadata[]>')
    expect(component).toContain('repositoryDisplayName(repository)')
    expect(component).not.toContain('fullValue: repository,')
    expect(component).not.toContain("git_commit_sha: 'main'")
  })
})
