import { mount, RouterLinkStub } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ProjectOverview from '@plugin/components/ProjectOverview.vue'

const passThrough = { template: '<div><slot name="prepend" /><slot /><slot name="append" /></div>' }
const stubs = {
  RouterLink: RouterLinkStub,
  VAlert: passThrough,
  VBtn: { template: '<button type="button"><slot /></button>' },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VChip: { template: '<span><slot /></span>' },
  VDivider: { template: '<hr />' },
  VIcon: { template: '<i aria-hidden="true" />' },
  VSkeletonLoader: { template: '<div class="skeleton" />' },
  VProgressLinear: { template: '<div class="progress" />' },
  VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VList: passThrough,
  VListItem: passThrough,
}

function mountOverview(overrides: Record<string, unknown> = {}) {
  return mount(ProjectOverview, {
    props: {
      experiments: [],
      experimentTotal: 0,
      jobs: [],
      jobTotal: 0,
      jobReadState: 'available',
      datasetVersionCount: 0,
      datasetReadState: 'available',
      snapshots: [],
      repositories: [],
      defaultResourcePool: null,
      canOpenCode: false,
      canManageProject: false,
      ...overrides,
    },
    global: { stubs },
  })
}

describe('ProjectOverview', () => {
  it('does not combine different desktop and mobile statistic labels into one accessible name', () => {
    const wrapper = mountOverview()
    for (const card of wrapper.findAll('.project-overview__stat-card')) expect(card.attributes('aria-label')).toBeUndefined()
    wrapper.unmount()
  })

  it('已有准备中或失败快照时不伪装为尚未创建', () => {
    for (const status of ['pending', 'failed']) {
      const wrapper = mountOverview({ snapshots: [{ id: 'snapshot', status }] })
      expect(wrapper.text()).toContain('尚未创建代码仓库')
      wrapper.unmount()
    }
  })
  it('实验列表只读了首页时，仍能从完整任务集合统计最新状态', () => {
    const wrapper = mountOverview({ experimentTotal: 12, experiments: [{ id: 'exp-1', name: 'First' }], jobTotal: 2,
      jobs: [{ id: 'job-1', experiment_id: 'exp-11', state: 'running' }, { id: 'job-2', experiment_id: 'exp-12', state: 'completed' }] })
    expect(wrapper.findAll('.project-overview__stat-value--desktop').map(item => item.text())).toEqual(['12', '1', '1', '0'])
    wrapper.unmount()
  })
  it('任务确认为零时显示零，任务分页不完整时保留未知', async () => {
    const wrapper = mountOverview({ experimentTotal: 12 })
    expect(wrapper.findAll('.project-overview__stat-value--desktop').slice(1, 3).map(item => item.text())).toEqual(['0', '0'])
    await wrapper.setProps({ jobTotal: 11, jobs: [{ id: 'job-1', experiment_id: 'exp-1', state: 'running' }] })
    expect(wrapper.findAll('.project-overview__stat-value--desktop').slice(1, 3).map(item => item.text())).toEqual(['—', '—'])
    wrapper.unmount()
  })
  it('代码失败不会显示尚未创建，并提供局部重试', async () => {
    const wrapper = mountOverview({ codeReadState: 'error' })
    expect(wrapper.text()).not.toContain('尚未创建代码仓库')
    expect(wrapper.text()).toContain('training_core.projectDetail.overview.code.loadFailed')
    const button = wrapper.get('button.training-load-state__retry')
    expect(button.text()).toContain('重试')
    await button.trigger('click'); expect(wrapper.emitted('retryCode')).toEqual([[]])
    wrapper.unmount()
  })
  it('代码无权限不提供失败重试，成员失败不伪造零人', () => {
    const wrapper = mountOverview({ codeReadState: 'forbidden', memberReadState: 'error', memberCount: 0 })
    expect(wrapper.text()).toContain('training_core.projectDetail.overview.code.noPermission')
    expect(wrapper.text()).toContain('training_core.projectDetail.overview.members.loadFailed')
    expect(wrapper.findAll('.project-overview__stat-value--mobile')[3]!.text()).toBe('—')
    expect(wrapper.emitted('retryCode')).toBeUndefined()
    wrapper.unmount()
  })
  it('成员重读时显示进度，避免旧权限提示', () => {
    const wrapper = mountOverview({ memberReadState: 'forbidden', memberLoading: true })
    expect(wrapper.find('.progress').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('training_core.projectDetail.overview.members.noPermission')
    wrapper.unmount()
  })
  it('概览资源未就绪时显示加载态而不是暂无读取权限', () => {
    const wrapper = mountOverview({
      loading: true,
      experimentReadState: 'forbidden',
      jobReadState: 'forbidden',
      datasetReadState: 'forbidden',
    })
    expect(wrapper.findAll('.project-overview__stat-skeleton').length).toBeGreaterThan(0)
    expect(wrapper.text()).not.toContain('training_core.projectDetail.overview.stats.experiments.noPermission')
    expect(wrapper.text()).not.toContain('training_core.projectDetail.overview.stats.jobs.noPermission')
    expect(wrapper.text()).not.toContain('training_core.projectDetail.overview.stats.datasets.noPermission')
    wrapper.unmount()
  })
  it('代码入口只承诺打开代码页，读取中不触发导航', async () => {
    const wrapper = mountOverview({ canOpenCode: true })
    expect(wrapper.text()).not.toContain('编辑代码')
    await wrapper.get('[aria-label="打开代码管理"]').trigger('click')
    expect(wrapper.emitted('openCode')).toEqual([[]])
    await wrapper.setProps({ loading: true })
    expect(wrapper.find('[aria-label="打开代码管理"]').exists()).toBe(false)
    expect(wrapper.emitted('openCode')).toHaveLength(1)
    wrapper.unmount()
  })
  it('matches the empty project structure and renders zero-valued summary statistics', () => {
    const wrapper = mountOverview()

    expect(wrapper.find('.project-overview__stats-section').exists()).toBe(true)
    expect(wrapper.findAll('.project-overview__stat-card')).toHaveLength(4)
    expect(wrapper.find('.project-overview__design-cards').exists()).toBe(true)
    expect(wrapper.findAll('.project-overview__design-card')).toHaveLength(3)
    expect(wrapper.text()).toContain('最新实验')
    expect(wrapper.text()).toContain('最新训练任务')
    expect(wrapper.text()).toContain('代码与仓库')
    expect(wrapper.text()).toContain('暂无实验')
    expect(wrapper.text()).toContain('暂无训练任务')
    expect(wrapper.find('.project-overview__design-card--job').text()).not.toContain('提交训练任务')
    expect(wrapper.text()).toContain('尚未创建代码仓库')
    expect(wrapper.text()).toContain('实验总数')
    expect(wrapper.text()).toContain('进行中实验')
    expect(wrapper.text()).toContain('已完成实验')
    expect(wrapper.text()).toContain('数据集版本')
    expect(wrapper.find('.project-overview__stat-value--desktop').text()).toBe('0')
  })

  it('renders actual snapshot, experiment, job and repository facts', () => {
    const wrapper = mountOverview({
      canOpenCode: true,
      experiments: [{ id: 'exp-1', name: '图像分类', created_at: '2026-08-16T10:00:00Z' }],
      experimentTotal: 1,
      jobTotal: 1,
      datasetVersionCount: 3,
      jobs: [{
        id: 'job-1',
        name: '训练任务 1',
        experiment_id: 'exp-1',
        state: 'running',
        dataset_version_ids: ['11111111-1111-4111-8111-111111111111'],
        dataset_version_labels: ['images:v2'],
        env_preset_version_label: 'pytorch:v4',
        updated_at: '2026-08-16T10:01:00Z',
      }],
      snapshots: [{ id: 'snapshot-1', repository_id: 'repo-1', commit_sha: 'abcdef1234567890abcdef1234567890abcdef12', commit_subject: '初始训练脚本', status: 'ready', created_at: '2026-08-16T09:00:00Z' }],
      repositories: [{ id: 'repo-1', url: 'https://gitea.example/ml/image-classification.git' }],
    })

    expect(wrapper.text()).toContain('image-classification')
    expect(wrapper.text()).toContain('图像分类')
    expect(wrapper.text()).toContain('images:v2')
    expect(wrapper.text()).toContain('运行中')
    expect(wrapper.text()).toContain('训练任务 1')
    expect(wrapper.text()).toContain('代码与仓库')
    expect(wrapper.findAll('.project-overview__stat-value--desktop').map(item => item.text())).toEqual(['1', '1', '0', '3'])
  })

  it('shows job experiment name from the job payload even when experiment list is only first page', () => {
    const wrapper = mountOverview({
      experiments: [{ id: 'exp-1', name: '图像分类', created_at: '2026-08-16T10:00:00Z' }],
      experimentTotal: 12,
      jobTotal: 1,
      jobs: [{
        id: 'job-1',
        name: '训练任务 1',
        experiment_id: 'exp-99',
        experiment_name: '实验 99',
        state: 'running',
        submitted_at: '2026-08-16T10:01:00Z',
      }],
    })

    expect(wrapper.find('.project-overview__design-card--job').text()).toContain('实验 99')
    wrapper.unmount()
  })

  it('does not invent job or dataset totals when their real read state is unavailable', () => {
    const wrapper = mountOverview({
      experimentTotal: 4,
      jobReadState: 'error',
      datasetReadState: 'forbidden',
      datasetVersionCount: null,
    })

    expect(wrapper.findAll('.project-overview__stat-value--desktop').map(item => item.text())).toEqual(['4', '—', '—', '—'])
    expect(wrapper.text()).toContain('加载失败')
    expect(wrapper.text()).toContain('暂无读取权限')
  })

  it('keeps a job loading failure honest instead of rendering a successful empty state', () => {
    const wrapper = mountOverview({ jobReadState: 'error' })

    expect(wrapper.text()).toContain('暂时无法加载训练任务')
    expect(wrapper.text()).toContain('加载失败')
  })
})

describe('overview dataset association', () => {
  const pid = '11111111-1111-4111-8111-111111111111'
  const dataset = '22222222-2222-4222-8222-222222222222'
  const version = '33333333-3333-4333-8333-333333333333'
  const other = '44444444-4444-4444-8444-444444444444'
  const experiment = { id: 'exp-1', name: 'CVAT验收' }
  const job = { id: 'job-1', project_id: pid, name: '训练任务', experiment_id: experiment.id, state: 'completed',
    dataset_version_ids: [version], dataset_version_labels: ['base_ui · 补新主页 · CVAT验收:v2'],
    dataset_version_refs: [{ version_id: version, dataset_id: dataset, label: 'base_ui · 补新主页 · CVAT验收:v2', archived: false }] }
  it('shows only real version refs and links both latest cards to the exact route', () => {
    const wrapper = mountOverview({projectId:pid,canReadDatasets:true,experiments:[experiment],experimentTotal:1,jobs:[job],jobTotal:1})
    const rows = wrapper.findAll('[data-test="overview-dataset"]')
    expect(rows).toHaveLength(2)
    for (const row of rows) {
      expect(row.find('dt').text()).toBe('数据集')
      expect(row.text()).toContain(job.dataset_version_labels[0])
      expect(row.findComponent(RouterLinkStub).props('to')).toEqual({path:'/plugins/training-core/datasets/'+dataset,query:{projectId:pid,tab:'versions',versionId:version}})
    }
    wrapper.unmount()
  })
  it('omits actual empty and unresolved rows, keeps safe known labels without linking unauthorized or archived targets',async () => {
    const wrapper = mountOverview({projectId:pid,canReadDatasets:true,experiments:[experiment],experimentTotal:1,jobs:[{...job,dataset_version_ids:[],dataset_version_labels:[],dataset_version_refs:[]}],jobTotal:1})
    expect(wrapper.findAll('[data-test="overview-dataset"]')).toHaveLength(0)
    await wrapper.setProps({jobs:[{...job,dataset_version_labels:[null],dataset_version_refs:[]}]})
    expect(wrapper.findAll('[data-test="overview-dataset"]')).toHaveLength(0)
    await wrapper.setProps({jobs:[{...job,dataset_version_refs:[{...job.dataset_version_refs[0],version_id:other}]}]})
    expect(wrapper.findAll('[data-test="overview-dataset"]')).toHaveLength(2)
    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(0)
    await wrapper.setProps({jobs:[job],canReadDatasets:false})
    expect(wrapper.findAll('[data-test="overview-dataset"]')).toHaveLength(2)
    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(0)
    await wrapper.setProps({canReadDatasets:true,jobs:[{...job,dataset_version_refs:[{...job.dataset_version_refs[0],archived:true}]}]})
    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(0)
    await wrapper.setProps({jobs:[{...job,project_id:other}]})
    expect(wrapper.findAll('[data-test="overview-dataset"]')).toHaveLength(0)
    wrapper.unmount()
  })
})
