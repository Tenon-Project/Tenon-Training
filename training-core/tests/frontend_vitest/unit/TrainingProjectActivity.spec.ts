import { flushPromises, shallowMount } from '@vue/test-utils'
import { defineComponent, onUnmounted, reactive } from 'vue'
import { afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import TrainingProjectDetail from '@plugin/TrainingProjectDetail.vue'
import ProjectActivityTable from '@plugin/components/ProjectActivityTable.vue'
import ProjectDetailHero from '@plugin/components/ProjectDetailHero.vue'
import { trainingEndpoints } from '@plugin/composables/trainingEndpoints.ts'
import { parseProjectJobStatusCounts } from '@plugin/composables/projectSummaryParsers.ts'

const state = vi.hoisted(() => ({
  route: null as { path: string; params: { projectId: string }; query: Record<string, string> } | null,
  get: vi.fn<(url: string, config?: { signal?: AbortSignal }) => Promise<unknown>>(),
  post: vi.fn<(url: string, payload: unknown, config?: unknown) => Promise<unknown>>(),
  confirm: vi.fn<() => Promise<boolean>>(),
  confirmPendingApproval: vi.fn(),
  showSuccess: vi.fn(), showError: vi.fn(), showInfo: vi.fn(),
  push: vi.fn(), replace: vi.fn(),
  manage: false,
  datasetRead: false,
  jobRead: true,
  realtime: null as null | { onInitialOpen?: () => void; onUpdate: (kind: string) => void },
}))
afterAll(async () => { await vi.dynamicImportSettled() })
vi.mock('@plugin/composables/useTrainingRealtimeStream.ts', () => ({ useTrainingRealtimeStream: (options: NonNullable<typeof state.realtime>) => { state.realtime = options } }))
vi.mock('vue-router', () => ({ useRoute: () => state.route, useRouter: () => ({ push: state.push, replace: state.replace, beforeEach: () => () => undefined }) }))
vi.mock('@plugin/composables/useTrainingApi.ts', () => ({
  trainingApiErrorStatus: () => null,
  trainingApiErrorMessage: (error: Error) => error.message,
  useTrainingApi: () => ({
    apiCall: async (request: (client: { get: typeof state.get; post: typeof state.post }) => Promise<unknown>, options?: { silent?: boolean }) => {
      try { return await request({ get: state.get, post: state.post }) }
      catch (error) { if (!options?.silent) state.showError((error as Error).message); throw error }
    },
    hasPermission: (name: string) => name === 'plugin.training-core.job.read' ? state.jobRead : ['plugin.training-core.project.read', 'plugin.training-core.experiment.read', 'plugin.training-workspace.workspace.write'].includes(name) || (state.manage && ['plugin.training-core.project.admin', 'plugin.training-core.experiment.write', 'plugin.training-core.job.cancel', 'plugin.training-core.job.delete', 'plugin.manage'].includes(name)) || (state.datasetRead && name === 'plugin.training-core.dataset.read'),
    confirm: state.confirm,
    confirmPendingApproval: state.confirmPendingApproval,
    showWarning: state.showInfo,
    showSuccess: state.showSuccess, showError: state.showError, showInfo: state.showInfo,
  }),
}))

const projectId = 'f0050000-0000-4000-8000-000000000001', secondProject = 'f0050000-0000-4000-8000-000000000004'
const experiment = { id: 'f0050000-0000-4000-8000-000000000002', project_id: projectId, name: 'Actual experiment' }
const job = { id: 'f0050000-0000-4000-8000-000000000003', project_id: projectId, experiment_id: experiment.id, experiment_name: experiment.name, entrypoint: 'Actual job', state: 'failed', can_archive: false, dataset_version_ids: [], dataset_version_labels: [] }
const experimentUrl = trainingEndpoints.projects.experiments(projectId, { page: 1, pageSize: 10 })
const jobUrl = trainingEndpoints.jobs.list({ project_id: projectId, page: 1, pageSize: 10 })
function page(list: unknown[]): object { return { list, total: list.length, maxPage: list.length ? 1 : 0, currentPage: 1, pageSize: 10 } }
let experiments: unknown, jobs: unknown
beforeEach(() => {
  state.route = reactive({ path: `/plugins/training-core/projects/${projectId}`, params: { projectId }, query: { tab: 'experiments' } })
  experiments = page([experiment]); jobs = page([job])
  state.manage = false
  state.datasetRead = false
  state.jobRead = true
  state.realtime = null
  state.get.mockReset(); state.post.mockReset(); state.push.mockReset(); state.replace.mockReset()
  state.showSuccess.mockClear(); state.showError.mockClear(); state.showInfo.mockClear()
  state.confirm.mockReset(); state.confirm.mockResolvedValue(true)
  state.get.mockImplementation(async url => {
    if (url === trainingEndpoints.projects.detail(projectId)) return { id: projectId, name: 'Actual project', ...(state.manage ? { can_manage_project: true } : {}) }
    if (url === trainingEndpoints.projects.detail(secondProject)) return { id: secondProject, name: 'Second project' }
    if (url === experimentUrl) return experiments
    if (url === jobUrl) return jobs
    return page([])
  })
})
function render() {
  return shallowMount(TrainingProjectDetail, { global: { renderStubDefaultSlot: true, stubs: {
    ProjectCodeWorkspace: defineComponent({ name: 'ProjectCodeWorkspace', props: ['projectId', 'active'], template: '<section />' }),
    ProjectSettingsPanel: defineComponent({ name: 'ProjectSettingsPanel', props: ['projectId', 'active'], template: '<section />' }),
  } } })
}
describe('项目活动父页真实读取状态接线', () => {
  it.each(['delete', 'cancel'])('批量%s在确认后切换页面不发旧写请求', async action => {
    state.manage = true
    state.route!.query.tab = 'jobs'; state.route!.query.pageSize = '10'
    jobs = page([{ ...job, state: action === 'cancel' ? 'running' : 'failed' }])
    let accept!: (result: boolean) => void
    state.confirm.mockImplementationOnce(() => new Promise(resolve => { accept = resolve }))
    const originalGet = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url.startsWith(trainingEndpoints.jobs.list({project_id:projectId})) ? Promise.resolve({...jobs as object,pageSize:Number(new URL(url,'http://localhost').searchParams.get('pageSize'))}) : originalGet(url,config))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { onBatchDeleteJobs(ids: string[]): Promise<void>; onBatchCancelJobs(ids: string[]): Promise<void> }
    const pending = action === 'delete' ? vm.onBatchDeleteJobs([job.id]) : vm.onBatchCancelJobs([job.id])
    expect(wrapper.findAllComponents(ProjectActivityTable).map(x=>({kind:x.props('kind'),items:x.props('items'),loading:x.props('loading'),read:x.props('readState'),canCancel:x.props('canBatchCancelJobs'),canDelete:x.props('canBatchDeleteJobs')}))).toEqual(expect.arrayContaining([expect.objectContaining({kind:'jobs',items:expect.arrayContaining([expect.objectContaining({id:job.id})]),loading:false,read:'available'})]))
    expect(state.confirm).toHaveBeenCalledTimes(1)
    state.route!.query.tab = 'experiments'; await flushPromises()
    state.route!.query.tab = 'jobs'; state.route!.query.pageSize = '10'; await flushPromises()
    accept(true); await pending
    expect(state.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it.each(['delete', 'cancel'])('批量%s不接受其他scope的ID', async action => {
    state.manage = true; state.route!.query.tab = 'jobs'; state.route!.query.pageSize = '10'
    jobs = page([{ ...job, state: action === 'cancel' ? 'running' : 'failed' }])
    const originalGet = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url.startsWith(trainingEndpoints.jobs.list({project_id:projectId})) ? Promise.resolve({...jobs as object,pageSize:Number(new URL(url,'http://localhost').searchParams.get('pageSize'))}) : originalGet(url,config))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { onBatchDeleteJobs(ids: string[]): Promise<void>; onBatchCancelJobs(ids: string[]): Promise<void> }
    await (action === 'delete' ? vm.onBatchDeleteJobs([job.id, secondProject]) : vm.onBatchCancelJobs([job.id, secondProject]))
    expect(state.confirm).not.toHaveBeenCalled(); expect(state.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('批量删除逐项核对真实当前权限、身份和提交确认，首个错误停止后续', async () => {
    state.manage = true; state.route!.query.tab = 'jobs'; state.route!.query.pageSize = '10'
    const second = {...job, id: 'f0050000-0000-4000-8000-000000000005'}
    jobs = page([job, second])
    const base = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url === trainingEndpoints.jobs.detail(job.id)
      ? Promise.resolve({...job, can_delete: true}) : base(url, config))
    state.post.mockResolvedValue({job_id:second.id,deleted:true,state:'deleted',storage_cleanup_pending:false})
    const originalGet = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url.startsWith(trainingEndpoints.jobs.list({project_id:projectId})) ? Promise.resolve({...jobs as object,pageSize:Number(new URL(url,'http://localhost').searchParams.get('pageSize'))}) : originalGet(url,config))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { onBatchDeleteJobs(ids: string[]): Promise<void> }
    await vm.onBatchDeleteJobs([job.id, second.id]); await flushPromises()
    expect(state.post).toHaveBeenCalledTimes(1)
    expect(state.post.mock.calls[0][0]).toBe(trainingEndpoints.jobs.delete(job.id))
    expect(state.post.mock.calls[0][1]).toEqual({confirm:true})
    expect(state.showSuccess).not.toHaveBeenCalled(); expect(state.showError).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('删除项目时直接打开本人确认，执行成功后返回列表', async () => {
    state.manage = true
    const wrapper = render()
    await flushPromises()
    state.post.mockResolvedValueOnce({ deleted: false, state: 'pending_approval', approval_id: 'request-1' })
    state.confirmPendingApproval.mockResolvedValueOnce('succeeded')
    wrapper.findComponent(ProjectDetailHero).vm.$emit('remove')
    await flushPromises()
    await vi.dynamicImportSettled()
    wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' }).vm.$emit('confirm', { preview_token: 'preview-token' })
    await flushPromises()
    expect(state.confirmPendingApproval).toHaveBeenCalledWith('request-1', expect.any(Function))
    expect(state.post).toHaveBeenCalledTimes(1)
    expect(state.push).toHaveBeenCalledWith('/plugins/training-core/projects')
    wrapper.unmount()
  })
  it('同项目刷新保留实验与成员摘要直到新响应返回', async () => {
    const wrapper = render(); await flushPromises()
    const initialHero = wrapper.findComponent(ProjectDetailHero).props()
    const previousGet = state.get.getMockImplementation()!
    let finish!: (value: unknown) => void
    state.get.mockImplementation((url, config) => url === trainingEndpoints.projects.detail(projectId)
      ? new Promise(resolve => { finish = resolve }) : previousGet(url, config))
    wrapper.findComponent(ProjectDetailHero).vm.$emit('refresh'); await flushPromises()
    const refreshing = wrapper.findComponent(ProjectDetailHero).props()
    expect(refreshing.loading).toBe(true)
    expect(refreshing.project).toEqual(initialHero.project)
    expect(refreshing.memberCount).toEqual(initialHero.memberCount)
    expect('submitExperimentId' in refreshing).toBe(false)
    expect('canSubmitJob' in refreshing).toBe(false)
    finish({ id: projectId, name: 'Actual project' }); await flushPromises()
    expect(wrapper.findComponent(ProjectDetailHero).props('loading')).toBe(false)
    wrapper.unmount()
  })
  it('实验创建拦截重复事件，失败重试复用意图且成功后生成新键', async () => {
    state.manage = true
    let reject!: (error: Error) => void
    state.post.mockImplementationOnce(() => new Promise((_yes, no) => { reject = no }))
      .mockResolvedValue({ id: experiment.id })
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void> }
    vm.expForm = { name: '实验', description: '' }
    const first = vm.onCreateExp(), duplicate = vm.onCreateExp()
    expect(state.post).toHaveBeenCalledTimes(1)
    reject(new Error('response lost')); await Promise.all([first, duplicate])
    await vm.onCreateExp()
    expect(state.post.mock.calls[1][2]).toEqual(state.post.mock.calls[0][2])
    vm.expForm = { name: '实验', description: '' }
    await vm.onCreateExp()
    expect(state.post.mock.calls[2][2]).not.toEqual(state.post.mock.calls[1][2])
    wrapper.unmount()
  })

  it.each(['create', 'delete'])('详情%s在途切换项目不污染新页面或跳转', async action => {
    state.manage = true
    let finish!: (value: unknown) => void
    state.post.mockImplementation(() => new Promise(yes => { finish = yes }))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void>; onDelete(payload: {preview_token:string}): Promise<void> }
    vm.expForm = { name: '原项目实验', description: '' }
    const pending = action === 'create' ? vm.onCreateExp() : vm.onDelete({preview_token:'preview-token'})
    if (action === 'delete') { void vm.onDelete({preview_token:'preview-token'}); expect(state.post).toHaveBeenCalledTimes(1) }
    state.route!.params.projectId = secondProject; state.route!.path = `/plugins/training-core/projects/${secondProject}`
    await flushPromises(); state.get.mockClear(); state.push.mockClear()
    vm.expForm = { name: '新项目草稿', description: '' }
    finish({ id: experiment.id, deleted: true }); await pending; await flushPromises()
    expect(state.push).not.toHaveBeenCalled()
    expect(state.get).not.toHaveBeenCalled()
    expect(vm.expForm.name).toBe('新项目草稿')
    wrapper.unmount()
  })

  it('权限撤销后旧创建与删除事件均不派发', async () => {
    state.manage = true
    const wrapper = render(); await flushPromises()
    state.manage = false
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void>; onDelete(payload: {preview_token:string}): Promise<void> }
    vm.expForm = { name: '被拒绝的实验', description: '' }
    await vm.onCreateExp(); await vm.onDelete({preview_token:'preview-token'})
    expect(state.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each(['create', 'delete'])('%s在途撤销权限后不通知、重载或跳转', async action => {
    state.manage = true
    let finish!: (value: unknown) => void
    state.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void>; onDelete(payload: {preview_token:string}): Promise<void> }
    vm.expForm = { name: '在途实验', description: '' }
    const pending = action === 'create' ? vm.onCreateExp() : vm.onDelete({preview_token:'preview-token'})
    state.manage = false; state.get.mockClear(); state.push.mockClear()
    finish({ id: experiment.id, deleted: true }); await pending; await flushPromises()
    expect(state.get).not.toHaveBeenCalled()
    expect(state.push).not.toHaveBeenCalled()
    expect(vm.expForm.name).toBe('在途实验')
    expect(state.showSuccess).not.toHaveBeenCalled()
    expect(state.showError).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each(['create', 'delete'])('%s在途卸载后不重载或跳转', async action => {
    state.manage = true
    let finish!: (value: unknown) => void
    state.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void>; onDelete(payload: {preview_token:string}): Promise<void> }
    vm.expForm = { name: '未提交草稿', description: '' }
    const pending = action === 'create' ? vm.onCreateExp() : vm.onDelete({preview_token:'preview-token'})
    wrapper.unmount(); state.get.mockClear(); state.push.mockClear()
    finish({ id: experiment.id, deleted: true }); await pending; await flushPromises()
    expect(state.get).not.toHaveBeenCalled()
    expect(state.push).not.toHaveBeenCalled()
    expect(vm.expForm.name).toBe('未提交草稿')
    expect(state.showSuccess).not.toHaveBeenCalled()
    expect(state.showError).not.toHaveBeenCalled()
  })

  it('实验创建失败后更改内容会生成新意图键', async () => {
    state.manage = true
    state.post.mockRejectedValueOnce(new Error('response lost')).mockResolvedValue({ id: experiment.id })
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void> }
    vm.expForm = { name: '原内容', description: '' }; await vm.onCreateExp()
    vm.expForm = { name: '新内容', description: '' }; await vm.onCreateExp()
    expect(state.post).toHaveBeenCalledTimes(2)
    expect(state.post.mock.calls[1][1]).toMatchObject({ name: '新内容' })
    expect(state.post.mock.calls[1][2]).not.toEqual(state.post.mock.calls[0][2])
    wrapper.unmount()
  })

  it.each(['create', 'delete'])('%s当前请求失败只通知一次并保留草稿', async action => {
    state.manage = true
    state.post.mockRejectedValue(new Error('操作失败'))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void>; onDelete(payload: {preview_token:string}): Promise<void> }
    vm.expForm = { name: '待重试实验', description: '' }
    await (action === 'create' ? vm.onCreateExp() : vm.onDelete({preview_token:'preview-token'}))
    expect(state.showError).toHaveBeenCalledExactlyOnceWith('操作失败')
    expect(vm.expForm.name).toBe('待重试实验')
    wrapper.unmount()
  })

  it.each(['create', 'delete'].flatMap(action => ['unmount', 'project', 'revoke'].map(scope => [action, scope])))('%s在%s后失败不弹旧错误', async (action, scope) => {
    state.manage = true
    let reject!: (error: Error) => void
    state.post.mockImplementation(() => new Promise((_resolve, no) => { reject = no }))
    const wrapper = render(); await flushPromises()
    const vm = wrapper.vm as unknown as { expForm: { name: string; description: string }; onCreateExp(): Promise<void>; onDelete(payload: {preview_token:string}): Promise<void> }
    vm.expForm = { name: '旧草稿', description: '' }
    const pending = action === 'create' ? vm.onCreateExp() : vm.onDelete({preview_token:'preview-token'})
    if (scope === 'unmount') wrapper.unmount()
    else if (scope === 'revoke') state.manage = false
    else { state.route!.params.projectId = secondProject; state.route!.path = `/plugins/training-core/projects/${secondProject}` }
    await flushPromises(); state.get.mockClear(); state.push.mockClear(); state.showError.mockClear()
    reject(new Error('过期错误')); await pending; await flushPromises()
    expect(state.showError).not.toHaveBeenCalled()
    expect(state.showSuccess).not.toHaveBeenCalled()
    expect(state.get).not.toHaveBeenCalled()
    expect(state.push).not.toHaveBeenCalled()
    if (scope !== 'unmount') wrapper.unmount()
  })

  it('only invalidates the matching project summary after a code write', async () => {
    state.route!.query = { tab: 'code' }
    const wrapper = render(); await flushPromises()
    state.get.mockClear()
    wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).vm.$emit('changed', secondProject)
    await flushPromises(); expect(state.get).not.toHaveBeenCalled()
    wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).vm.$emit('changed', projectId)
    await flushPromises()
    expect(state.get).toHaveBeenCalledTimes(1)
    expect(state.get.mock.calls.every(([url]) => url.includes('code-repositories'))).toBe(true)
    wrapper.unmount()
  })
  it('does not throw when the lazy code panel is still a loading placeholder', async () => {
    state.route!.query = { tab: 'code' }
    const wrapper = render()
    await flushPromises()
    expect(state.realtime).not.toBeNull()
    expect(() => state.realtime!.onInitialOpen?.()).not.toThrow()
    expect(() => state.realtime!.onUpdate('code')).not.toThrow()
    wrapper.getComponent(ProjectDetailHero).vm.$emit('refresh')
    await flushPromises()
    wrapper.unmount()
  })

  it('首次 SSE 连接与代码状态事件主动刷新当前代码页，后台页仅标记失效', async () => {
    state.route!.query = { tab: 'code' }
    const refreshed = vi.fn().mockResolvedValue(undefined)
    const panel = defineComponent({
      name: 'ProjectCodeWorkspace',
      props: ['projectId', 'active'],
      setup(_, { expose }) { expose({ refresh: refreshed }) },
      template: '<section />',
    })
    const wrapper = shallowMount(TrainingProjectDetail, { global: { renderStubDefaultSlot: true, stubs: { ProjectCodeWorkspace: panel } } })
    await flushPromises()
    expect(state.realtime).not.toBeNull()
    state.get.mockClear()
    refreshed.mockClear()
    state.realtime!.onInitialOpen?.()
    await flushPromises()
    expect(refreshed).toHaveBeenCalledTimes(1)
    expect(state.get.mock.calls.every(([url]) => url.includes('code-repositories'))).toBe(true)
    state.realtime!.onUpdate('code')
    await flushPromises()
    expect(refreshed).toHaveBeenCalledTimes(2)
    state.route!.query = { tab: 'experiments' }
    await flushPromises()
    state.realtime!.onUpdate('code')
    await flushPromises()
    expect(refreshed).toHaveBeenCalledTimes(2)
    state.route!.query = { tab: 'code' }
    await flushPromises()
    expect(refreshed).toHaveBeenCalledTimes(3)
    wrapper.unmount()
  })

  it('keeps the code panel mounted during same-project refresh and refreshes it once', async () => {
    state.route!.query = { tab: 'code' }
    const refreshed = vi.fn().mockResolvedValue(undefined), unmounted = vi.fn()
    const panel = defineComponent({
      props: ['projectId'],
      setup(_, { expose }) { expose({ refresh: refreshed }); onUnmounted(unmounted) },
      template: '<section />',
    })
    const wrapper = shallowMount(TrainingProjectDetail, { global: { renderStubDefaultSlot: true, stubs: { ProjectCodeWorkspace: panel } } })
    await flushPromises()
    let complete!: (value: unknown) => void
    const previous = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url === trainingEndpoints.projects.detail(projectId)
      ? new Promise(resolve => { complete = resolve }) : previous(url, config))
    wrapper.getComponent(ProjectDetailHero).vm.$emit('refresh')
    await flushPromises()
    expect(refreshed).toHaveBeenCalledTimes(1)
    expect(unmounted).not.toHaveBeenCalled()
    complete({ id: projectId, name: 'Refreshed project' })
    await flushPromises()
    expect(unmounted).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('retains code in the shared project frame when switching tabs', async () => {
    state.route!.query = { tab: 'code' }
    const wrapper = render()
    await flushPromises()
    expect(wrapper.findAllComponents(ProjectDetailHero)).toHaveLength(1)
    expect(wrapper.findAllComponents({ name: 'VTabs' })).toHaveLength(1)
    expect(wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).props('projectId')).toBe(projectId)
    const panelInstance = wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).vm
    expect(wrapper.getComponent(ProjectDetailHero).props('sectionLabel')).toBe('training_core.projectDetail.tabs.code')
    state.route!.query = { tab: 'members' }
    await flushPromises()
    expect(wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).props('active')).toBe(false)
    expect(wrapper.getComponent(ProjectDetailHero).props('sectionLabel')).toBe('training_core.projectDetail.tabs.members')
    state.route!.query = { tab: 'code' }
    await flushPromises()
    expect(wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).props('active')).toBe(true)
    expect(wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).vm).toBe(panelInstance)
    wrapper.unmount()
  })

  it('does not visit code before activation and discards the visited state for a different project', async () => {
    const wrapper = render(); await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(false)
    state.route!.query = { tab: 'code' }; await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(true)
    state.route!.query = { tab: 'members' }; await flushPromises()
    state.route!.params.projectId = secondProject
    state.route!.path = `/plugins/training-core/projects/${secondProject}`
    await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(false)
    state.route!.query = { tab: 'code' }; await flushPromises()
    expect(wrapper.getComponent({ name: 'ProjectCodeWorkspace' }).props('projectId')).toBe(secondProject)
    wrapper.unmount()
  })

  it('does not mount code content when the project read fails', async () => {
    state.route!.query = { tab: 'code' }
    state.get.mockRejectedValue(new Error('denied'))
    const wrapper = render()
    await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps tab navigation with permission filtering and the existing route guard', async () => {
    state.jobRead = false
    const wrapper = render()
    await flushPromises()
    const tabs = wrapper.getComponent({ name: 'VTabs' })
    const values = wrapper.findAllComponents({ name: 'VTab' }).map(tab => tab.props('value'))
    expect(values).not.toContain('jobs')
    expect(values).not.toContain('datasets')
    expect(wrapper.find('.training-project-detail__mobile-navigation').exists()).toBe(false)
    tabs.vm.$emit('update:modelValue', 'jobs')
    await flushPromises()
    expect(state.push).toHaveBeenCalledWith({ query: {} })
    state.push.mockClear()
    tabs.vm.$emit('update:modelValue', 'overview')
    await flushPromises()
    expect(state.push).toHaveBeenCalledWith({ query: {} })
    wrapper.unmount()
  })

  it('没有任务读取权限时不读取任务，也不使用响应中的任务状态', async () => {
    state.jobRead = false
    const previousGet = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url === trainingEndpoints.projects.detail(projectId)
      ? Promise.resolve({ id: projectId, name: 'Actual project', job_status_counts: { running: 1, queued: 0, completed: 0, error: 0 }, project_status: 'running' }) : previousGet(url, config))
    const wrapper = render(); await flushPromises()
    expect(state.get.mock.calls.some(([url]) => url.startsWith(trainingEndpoints.jobs.list()))).toBe(false)
    expect(wrapper.findComponent(ProjectDetailHero).props('statusLabel')).toBe('未知状态')
    wrapper.unmount()
  })
  it.each([
    [{ running: 1, queued: 0, completed: 204, error: 0 }, 'running', '运行中'],
    [{ running: 0, queued: 1, completed: 204, error: 0 }, 'running', '运行中'],
    [{ running: 0, queued: 0, completed: 204, error: 3 }, 'idle', '空闲中'],
    [{ running: 0, queued: 0, completed: 204, error: 3 }, 'error', '错误'],
    [null, null, '未知状态'],
  ])('头部使用服务端全项目状态 %j，而非当前任务页', async (counts, status, label) => {
    const previousGet = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url === trainingEndpoints.projects.detail(projectId)
      ? Promise.resolve({ id: projectId, name: 'Actual project', job_status_counts: counts, project_status: status }) : previousGet(url, config))
    const wrapper = render(); await flushPromises()
    expect(wrapper.findComponent(ProjectDetailHero).props('statusLabel')).toBe(label)
    expect(wrapper.findAllComponents(ProjectActivityTable)[1]!.props('items')).toMatchObject([job])
    wrapper.unmount()
  })
  it.each([undefined, null, {}, { running: true, queued: 0, completed: 0, error: 0 }, { running: -1, queued: 0, completed: 0, error: 0 }])('无效项目状态%j保持未知，不转换为零', value => {
    expect(parseProjectJobStatusCounts(value)).toBeNull()
  })
  it('切换项目后停止读取旧数据集后续页，迟到计数不能覆盖当前项目', async () => {
    state.datasetRead = true
    let release!: (value: unknown) => void
    const previousGet = state.get.getMockImplementation()!
    const firstDatasetPage = trainingEndpoints.projects.datasets(projectId, { page: 1, pageSize: 200 })
    const secondDatasetPage = trainingEndpoints.projects.datasets(projectId, { page: 2, pageSize: 200 })
    state.get.mockImplementation((url, config) => url === firstDatasetPage ? new Promise(resolve => { release = resolve }) : previousGet(url, config))
    const wrapper = render(); await flushPromises()
    state.route!.params.projectId = secondProject; state.route!.path = `/plugins/training-core/projects/${secondProject}`
    await flushPromises()
    release({ list: Array.from({ length: 200 }, (_, index) => ({ id: String(index), project_id: projectId, name: 'Dataset', version_count: 1 })), currentPage: 1, maxPage: 2 })
    await flushPromises()
    expect(state.get.mock.calls.some(([url]) => url === secondDatasetPage)).toBe(false)
    expect(wrapper.findComponent(ProjectDetailHero).props('project')).toEqual({ id: secondProject, name: 'Second project' })
    wrapper.unmount()
  })
  it.each([false, true])('项目详情不显示工作区跳转并回退旧链接，管理权限 %s', async manage => {
    state.manage = manage
    state.route!.query = { tab: 'workspace' }
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('v-tab-stub[value="workspace"]').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'VTabs' }).props('modelValue')).toBe('overview')
    wrapper.findComponent({ name: 'VTabs' }).vm.$emit('update:modelValue', 'workspace'); await flushPromises()
    expect(state.push).not.toHaveBeenCalled()
    wrapper.findComponent({ name: 'VTabs' }).vm.$emit('update:modelValue', 'code'); await flushPromises()
    expect(state.push).toHaveBeenCalledWith({ query: { tab: 'code' } })
    wrapper.unmount()
  })
  it('越界页重新读取有效末页，仅原URL仍有效时替换页号', async () => {
    state.route!.query = { tab: 'jobs', page: '3', pageSize: '5' }
    const previousGet = state.get.getMockImplementation()!
    const base = trainingEndpoints.jobs.list({ project_id: projectId })
    state.get.mockImplementation((url, config) => {
      if (!url.startsWith(base)) return previousGet(url, config)
      const requested = Number(new URL('http://localhost' + url).searchParams.get('page'))
      const size = Number(new URL('http://localhost' + url).searchParams.get('pageSize'))
      return Promise.resolve({ list: requested === 3 ? [] : [job], total: 1, maxPage: 1, currentPage: 1, pageSize: size })
    })
    const wrapper = render(); await flushPromises()
    expect(wrapper.findAllComponents(ProjectActivityTable)[1]!.props('page')).toBe(1)
    expect(state.replace.mock.calls.some(([value]) => value.query?.page === undefined && value.query?.pageSize === '5')).toBe(true)
    wrapper.unmount()
  })
  it('初始第二页在途时后退到第一页，中止旧页且不覆盖URL意图', async () => {
    state.route!.query = { tab: 'jobs', page: '2', pageSize: '5' }
    let resolveOld: (value: unknown) => void = () => undefined
    const previousGet = state.get.getMockImplementation()!
    const secondUrl = trainingEndpoints.jobs.list({ project_id: projectId, page: 2, pageSize: 5 })
    const firstUrl = trainingEndpoints.jobs.list({ project_id: projectId, page: 1, pageSize: 5 })
    const value = { list: [job], total: 1, maxPage: 1, currentPage: 1, pageSize: 5 }
    state.get.mockImplementation((url, config) => url === secondUrl ? new Promise(resolve => { resolveOld = resolve }) : url === firstUrl ? Promise.resolve(value) : previousGet(url, config))
    const wrapper = render(); await flushPromises()
    const request = state.get.mock.calls.find(([url]) => url === secondUrl)!
    state.route!.query = { tab: 'jobs', pageSize: '5' }; await flushPromises()
    expect(request[1]!.signal!.aborted).toBe(true)
    resolveOld({ list: [], total: 1, maxPage: 1, currentPage: 1, pageSize: 5 }); await flushPromises()
    expect(wrapper.findAllComponents(ProjectActivityTable)[1]!.props('page')).toBe(1)
    expect(state.route!.query.page).toBeUndefined()
    expect(state.replace.mock.calls.some(([value]) => value.query?.page === '2')).toBe(false)
    wrapper.unmount()
  })
  it('项目读取结束但不可用时不保持永久加载标题', async () => {
    const wrapper = shallowMount(ProjectDetailHero, { props: { project: null, ownerLabel: '', createdAt: '', statusLabel: '', canManageProject: false, loading: false }, global: { renderStubDefaultSlot: true } })
    expect(wrapper.get('h1').text()).toBe('项目详情')
    await wrapper.setProps({ loading: true }); expect(wrapper.get('h1').text()).toBe('加载中...')
    wrapper.unmount()
  })
  it.each([null, {}])('无效列表响应 %j 显示error，刷新后恢复成功集合', async invalid => {
    experiments = invalid; jobs = invalid
    const wrapper = render(); await flushPromises()
    const tables = wrapper.findAllComponents(ProjectActivityTable)
    expect(tables).toHaveLength(2)
    for (const table of tables) { expect(table.props('readState')).toBe('error'); expect(table.props('items')).toEqual([]) }
    experiments = page([experiment]); jobs = page([job])
    tables[0]!.vm.$emit('retry'); await flushPromises()
    expect(tables[0]!.props('readState')).toBe('available')
    expect(tables[0]!.props('items')).toMatchObject([experiment])
    expect(tables[1]!.props('items')).toMatchObject([job])
    wrapper.unmount()
  })
  it('当前项目详情有效，失败或外来资源不导航', async () => {
    const wrapper = render(); await flushPromises()
    const tables = wrapper.findAllComponents(ProjectActivityTable)
    tables[0]!.vm.$emit('details', experiment.id); tables[1]!.vm.$emit('details', job.id)
    expect(state.push.mock.calls).toEqual([[`/plugins/training-core/experiments/${experiment.id}`], [`/plugins/training-core/jobs/${job.id}`]])
    state.push.mockClear(); tables[0]!.vm.$emit('details', 'foreign'); expect(state.push).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('任务列表定位实验仅导航到当前任务所属实验且要求实验读取权限', async () => {
    const wrapper = render(); await flushPromises()
    const tables = wrapper.findAllComponents(ProjectActivityTable)
    expect(tables[1]!.props('experimentReadable')).toBe(true)
    tables[1]!.vm.$emit('locateExperiment', experiment.id); await flushPromises()
    expect(state.push).toHaveBeenCalledWith(`/plugins/training-core/experiments/${experiment.id}`)
    state.push.mockClear(); tables[1]!.vm.$emit('locateExperiment', secondProject); await flushPromises()
    expect(state.push).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('项目切换中止旧请求，迟到成功不能覆盖新项目', async () => {
    let resolveOld: (value: unknown) => void = () => undefined
    const previousGet = state.get.getMockImplementation()!
    state.get.mockImplementation((url, config) => url === experimentUrl
      ? new Promise(resolve => { resolveOld = resolve }) : previousGet(url, config))
    const wrapper = render(); await flushPromises()
    const request = state.get.mock.calls.find(([url]) => url === experimentUrl)!
    expect(wrapper.findComponent({ name: 'VTabs' }).props('disabled')).toBe(false)
    state.route!.params.projectId = secondProject; state.route!.path = `/plugins/training-core/projects/${secondProject}`
    await flushPromises()
    expect(request[1]!.signal!.aborted).toBe(true)
    resolveOld(page([experiment])); await flushPromises()
    expect(wrapper.findComponent(ProjectDetailHero).props('project')).toEqual({ id: secondProject, name: 'Second project' })
    expect(wrapper.findAllComponents(ProjectActivityTable)[0]!.props('items')).toEqual([])
    expect(wrapper.findComponent({ name: 'VTabs' }).props('disabled')).toBe(false)
    wrapper.unmount()
  })
  it('实验列表行内删除走审批确认并刷新名单，且仅在拥有写权限时展示入口', async () => {
    state.manage = true
    state.post.mockResolvedValueOnce({ deleted: true, state: 'deleted' })
    const wrapper = render(); await flushPromises()
    const tables = wrapper.findAllComponents(ProjectActivityTable)
    expect(tables[0]!.props('canDeleteExperiment')).toBe(true)
    tables[0]!.vm.$emit('delete', experiment.id); await flushPromises()
    expect(state.confirm).toHaveBeenCalledTimes(1)
    expect(state.post).toHaveBeenCalledTimes(1)
    expect(state.post.mock.calls[0]![0]).toBe(trainingEndpoints.experiments.delete(experiment.id))
    expect(state.showSuccess).toHaveBeenCalledWith('实验已删除')
    const experimentLoads = state.get.mock.calls.filter(([url]) => url === experimentUrl)
    expect(experimentLoads.length).toBeGreaterThanOrEqual(2)
    wrapper.unmount()

    state.manage = false
    const limited = render(); await flushPromises()
    expect(limited.findAllComponents(ProjectActivityTable)[0]!.props('canDeleteExperiment')).toBe(false)
    limited.unmount()
  })
  it('确认删除期间撤销权限或重复点击均不提交', async () => {
    state.manage = true
    let finish!: (confirmed: boolean) => void
    state.confirm.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const wrapper = render(); await flushPromises()
    const table = wrapper.findAllComponents(ProjectActivityTable)[0]!
    table.vm.$emit('delete', experiment.id)
    table.vm.$emit('delete', experiment.id)
    expect(state.confirm).toHaveBeenCalledTimes(1)
    state.manage = false
    finish(true); await flushPromises()
    expect(state.post).not.toHaveBeenCalled()
    expect(table.props('deletingId')).toBe('')
    wrapper.unmount()
  })
  it('切换项目再返回后，旧删除请求结束不会解锁新请求', async () => {
    state.manage = true
    const pending: Array<(result: unknown) => void> = []
    state.post.mockImplementation(() => new Promise(resolve => pending.push(resolve)))
    const wrapper = render(); await flushPromises()
    const table = () => wrapper.findAllComponents(ProjectActivityTable)[0]!
    table().vm.$emit('delete', experiment.id); await flushPromises()
    for (const id of [secondProject, projectId]) {
      state.route!.params.projectId = id
      state.route!.path = `/plugins/training-core/projects/${id}`
      await flushPromises()
    }
    table().vm.$emit('delete', experiment.id); await flushPromises()
    expect(pending).toHaveLength(2)
    pending[0]!({ deleted: true }); await flushPromises()
    expect(state.showSuccess).not.toHaveBeenCalled()
    expect(table().props('deletingId')).toBe(experiment.id)
    pending[1]!({ deleted: true }); await flushPromises()
    expect(state.showSuccess).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
  it.each([['expired', '确认已失效'], ['pending_approval_unavailable', '审批暂不可用']])('删除实验返回 %s 时保留原列表', async (status, label) => {
    state.manage = true
    const wrapper = render(); await flushPromises()
    state.get.mockClear()
    state.post.mockResolvedValueOnce({ deleted: false, state: status })
    wrapper.findAllComponents(ProjectActivityTable)[0]!.vm.$emit('delete', experiment.id)
    await flushPromises()
    expect(state.showError).toHaveBeenCalledWith(label)
    expect(state.get).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('实验删除取消、审批待定与过期重试均按后端状态反馈且不误刷新', async () => {
    state.manage = true
    const wrapper = render(); await flushPromises()
    const table = () => wrapper.findAllComponents(ProjectActivityTable)[0]!

    state.confirm.mockResolvedValueOnce(false)
    table().vm.$emit('delete', experiment.id); await flushPromises()
    expect(state.post).not.toHaveBeenCalled()

    state.confirm.mockResolvedValue(true)
    state.post.mockResolvedValueOnce({ deleted: false, state: 'pending_approval', approval_id: 'a1' })
    table().vm.$emit('delete', experiment.id); await flushPromises()
    expect(state.showInfo).toHaveBeenLastCalledWith('等待审批')

    state.post.mockResolvedValueOnce({ deleted: false, state: 'expired', approval_id: 'old' })
    table().vm.$emit('delete', experiment.id); await flushPromises()
    expect(state.showError).toHaveBeenLastCalledWith('确认已失效，请重新提交删除申请。')

    state.post.mockResolvedValueOnce({ deleted: true, state: 'deleted' })
    table().vm.$emit('delete', experiment.id); await flushPromises()
    expect(state.post.mock.calls[2]![1]).toEqual({ approval_token: 'retry-delete-experiment:old' })
    wrapper.unmount()
  })
  it('实验删除请求失败只提示一次并释放删除锁，不误刷新列表', async () => {
    state.manage = true
    state.post.mockRejectedValueOnce(new Error('删除失败'))
    const wrapper = render(); await flushPromises()
    const before = state.get.mock.calls.filter(([url]) => url === experimentUrl).length
    wrapper.findAllComponents(ProjectActivityTable)[0]!.vm.$emit('delete', experiment.id); await flushPromises()
    expect(state.showError).toHaveBeenCalledExactlyOnceWith('删除失败')
    expect(state.get.mock.calls.filter(([url]) => url === experimentUrl).length).toBe(before)
    expect(wrapper.findAllComponents(ProjectActivityTable)[0]!.props('deletingId')).toBe('')
    wrapper.unmount()
  })
})
