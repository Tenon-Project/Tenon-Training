import { flushPromises, shallowMount } from '@vue/test-utils'
import { afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { reactive } from 'vue'
import TrainingProjectDetail from '../../frontend/TrainingProjectDetail.vue'
import { trainingEndpoints } from '../../frontend/composables/trainingEndpoints.ts'

const projectId = 'f0050000-0000-4000-8000-000000000001'
afterAll(async () => { await vi.dynamicImportSettled() })
const state = vi.hoisted(() => ({ permissions: [] as string[], scopedManager: false, push: vi.fn(), replace: vi.fn(), list: vi.fn(), route: { path: '', params: { projectId: '' }, query: {} as Record<string, string> } }))
vi.mock('vue-router', () => ({ useRoute: () => state.route, useRouter: () => ({ push: state.push, replace: state.replace, beforeEach: () => () => undefined }) }))
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: () => null, useTrainingApi: () => ({ hasPermission: (name: string) => state.permissions.includes(name), apiCall: async (request: (client: { get: (url: string) => Promise<unknown> }) => Promise<unknown>) => request({ get: async url => url === trainingEndpoints.projects.detail(projectId) ? { id: projectId, name: 'Project', can_manage_project: state.scopedManager } : { list: [], total: 0, currentPage: 1, maxPage: 0, pageSize: 10 } }), showSuccess: vi.fn(), showError: vi.fn() }) }))
beforeEach(() => {
  state.permissions = reactive(['plugin.training-core.project.read', 'plugin.training-workspace.workspace.write'])
  state.scopedManager = false
  state.route = { path: '/plugins/training-core/projects/' + projectId, params: { projectId }, query: { tab: 'workspace' } }
  state.push.mockReset(); state.replace.mockReset(); state.list.mockReset().mockResolvedValue([{ plugin_id: 'training-workspace', component_name: 'WorkspaceManager', route_path: '/plugins/training-workspace/sessions' }])
})
const render = () => shallowMount(TrainingProjectDetail, { global: { renderStubDefaultSlot: true, provide: { pluginFrontendHost: { listComponents: state.list } } } })
describe('项目工作区入口最小权限', () => {
  it('discards retained code when project permission is revoked', async () => {
    state.route.query = { tab: 'code' }
    const wrapper = render(); await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(true)
    state.permissions.splice(state.permissions.indexOf('plugin.training-core.project.read'), 1)
    await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(false)
    wrapper.unmount()
  })
  it('does not mount the code panel without project read permission', async () => {
    state.permissions = []
    state.route.query = { tab: 'code' }
    const wrapper = render(); await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectCodeWorkspace' }).exists()).toBe(false)
    wrapper.unmount()
  })
  it.each([false, true])('仅私有编辑权限不能通过伪造项目管理事实%s进入工作区列表', async scoped => {
    state.scopedManager = scoped
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('v-tab-stub[value="workspace"]').exists()).toBe(false)
    wrapper.findComponent({ name: 'VTabs' }).vm.$emit('update:modelValue', 'workspace'); await flushPromises()
    expect(state.list).not.toHaveBeenCalled(); expect(state.push).not.toHaveBeenCalled()
    wrapper.findComponent({ name: 'VTabs' }).vm.$emit('update:modelValue', 'code'); await flushPromises()
    expect(state.push).toHaveBeenCalledWith({ query: { tab: 'code' } })
    wrapper.unmount()
  })
  it.each([[false, false], [false, true], [true, false], [true, true]])('系统管理权限%s仍需真实项目管理归属%s', async (systemManager, scoped) => {
    state.permissions.push('plugin.training-core.project.admin'); state.scopedManager = scoped
    if (systemManager) state.permissions.push('plugin.manage')
    state.route.query = { tab: 'settings' }
    const wrapper = render(); await flushPromises()
    expect(wrapper.find('v-tab-stub[value="workspace"]').exists()).toBe(systemManager && scoped)
    wrapper.findComponent({ name: 'VTabs' }).vm.$emit('update:modelValue', 'workspace'); await flushPromises()
    if (systemManager && scoped) expect(state.push).toHaveBeenCalledWith('/plugins/training-workspace/sessions')
    else expect(state.list).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
