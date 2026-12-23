import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, reactive } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectSettingsPanel from '@plugin/components/ProjectSettingsPanel.vue'
type RouteLike = { path: string; query: Record<string, unknown> }
type Guard = (to: RouteLike, from: RouteLike) => Promise<boolean>
const state = vi.hoisted(() => ({ route: null as RouteLike | null, guard: null as Guard | null, leaveGuard: null as Guard | null, push: vi.fn(), applied: vi.fn(), confirm: vi.fn(), dirty: false, allowed: true }))
vi.mock('vue-router', () => ({ useRoute: () => state.route, useRouter: () => ({ push: state.push, beforeEach: (guard: Guard) => { state.guard = guard; state.leaveGuard = guard; return () => { state.guard = null; state.leaveGuard = null } } }) }))
vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
vi.mock('@plugin/composables/useTrainingApi.ts', () => ({ useTrainingApi: () => ({ confirm: state.confirm, hasPermission: () => state.allowed }) }))
const child = (name: string) => ({ name, props: ['active', 'ready'], template: '<div />' })
const notification = defineComponent({ name: 'ProjectNotificationPreferences', props: ['active', 'ready'], emits: ['dirty'], setup(_, { emit }) { emit('dirty', state.dirty); return () => h('div') } })
const stubs = { VList: { template: '<div><slot /></div>' }, VListItem: { props: ['title', 'disabled'], template: '<button :disabled="disabled">{{ title }}</button>' }, VSelect: true, VDivider: true, VProgressLinear: true, ProjectResourcePoolSettings: child('ProjectResourcePoolSettings'), ProjectNotificationPreferences: notification, ProjectWebhookSettings: child('ProjectWebhookSettings'), ProjectSecretSettings: child('ProjectSecretSettings') }
const projectId = 'f0050000-0000-4000-8000-000000000001'
const create = (overrides = {}, extra: Record<string, unknown> = {}) => mount(ProjectSettingsPanel, { props: { projectId, projectReadable: true, loading: false, active: true, canManageResourcePool: true, resourcePoolBinding: null, canManageWebhooks: true, canReadSecrets: true, canWriteSecrets: true, ...overrides }, global: { stubs }, ...extra })
beforeEach(() => {
  state.route = reactive({ path: '/plugins/training-core/projects/' + projectId, query: { tab: 'settings' } })
  state.guard = null; state.leaveGuard = null; state.applied.mockReset(); state.confirm.mockReset().mockResolvedValue(true); state.dirty = false; state.allowed = true
  state.push.mockReset().mockImplementation(async ({ query }: { query: Record<string, unknown> }) => {
    const from = { path: state.route!.path, query: { ...state.route!.query } }, to = { path: state.route!.path, query }
    if (state.guard && !await state.guard(to, from)) return
    state.route!.query = query; state.applied(query)
  })
})
describe('项目设置分组导航', () => {
  it('跨插件目录读取前确认，取消不执行，接受仅授权当前动作并注销守卫', async () => {
    state.dirty = true; state.confirm.mockResolvedValueOnce(false)
    const wrapper = create(), action = vi.fn(async (current: () => boolean, authorize: (path: string) => void) => { expect(current()).toBe(true); authorize('/target'); expect(await state.guard!({ path: '/target', query: {} }, state.route!)).toBe(true) })
    const preflight = wrapper.emitted('navigationGuard')![0]![0] as (action: typeof action) => Promise<void>
    await preflight(action); expect(action).not.toHaveBeenCalled()
    await preflight(action); expect(action).toHaveBeenCalledTimes(1); expect(state.confirm).toHaveBeenCalledTimes(2)
    state.confirm.mockResolvedValueOnce(false)
    expect(await state.guard!({ path: '/target', query: {} }, state.route!)).toBe(false)
    wrapper.unmount(); expect(state.guard).toBeNull()
    await preflight(action); expect(action).toHaveBeenCalledTimes(1)
  })
  it.each(['project', 'permission', 'active', 'route', 'unmount'])('跨插件目录等待中%s变化拒绝迟到导航，不放行其他目标', async kind => {
    state.dirty = true; const wrapper = create()
    const preflight = wrapper.emitted('navigationGuard')![0]![0] as (action: (current: () => boolean, authorize: (path: string) => void) => Promise<void>) => Promise<void>
    let release!: () => void, current!: () => boolean, authorize!: (path: string) => void
    const action = vi.fn(async (check: () => boolean, permit: (path: string) => void) => { current = check; authorize = permit; await new Promise<void>(resolve => { release = resolve }) })
    const pending = preflight(action); await flushPromises()
    await preflight(action); expect(action).toHaveBeenCalledTimes(1)
    state.confirm.mockResolvedValueOnce(false); expect(await state.guard!({ path: '/other', query: {} }, state.route!)).toBe(false)
    if (kind === 'project') { await wrapper.setProps({ projectId: projectId + 'x' }); await wrapper.setProps({ projectId }) }
    if (kind === 'permission') { await wrapper.setProps({ projectReadable: false }); await wrapper.setProps({ projectReadable: true }) }
    if (kind === 'active') { await wrapper.setProps({ active: false }); await wrapper.setProps({ active: true }) }
    if (kind === 'route') { await state.push({ query: { tab: 'settings', settingsGroup: 'resources' } }); await flushPromises() }
    if (kind === 'unmount') wrapper.unmount()
    expect(current()).toBe(false); authorize('/target'); release(); await pending
    if (kind !== 'unmount') { if (kind !== 'route') { state.confirm.mockResolvedValueOnce(false); expect(await state.guard!({ path: '/target', query: {} }, state.route!)).toBe(false) } wrapper.unmount() }
  })
  it('默认通知页，仅激活选中分组，切换写入URL并保留原query', async () => {
    state.route!.query.source = 'project'; const wrapper = create()
    expect(wrapper.findComponent({ name: 'ProjectNotificationPreferences' }).props('active')).toBe(true)
    expect(wrapper.findComponent({ name: 'ProjectResourcePoolSettings' }).props('active')).toBe(false)
    await wrapper.findAll('button')[0]!.trigger('click'); await flushPromises()
    expect(state.applied).toHaveBeenCalledWith({ tab: 'settings', source: 'project', settingsGroup: 'resources' })
    expect(wrapper.findComponent({ name: 'ProjectResourcePoolSettings' }).props('active')).toBe(true); wrapper.unmount()
  })
  it('刷新恢复group，重复或无权限分组回退通知', async () => {
    state.route!.query.settingsGroup = 'integrations'; const wrapper = create()
    expect(wrapper.findComponent({ name: 'ProjectWebhookSettings' }).props('active')).toBe(true)
    state.route!.query.settingsGroup = ['resources', 'integrations']; await flushPromises(); expect(wrapper.findComponent({ name: 'ProjectNotificationPreferences' }).props('active')).toBe(true)
    await wrapper.setProps({ canManageResourcePool: false, canManageWebhooks: false, canReadSecrets: false }); expect(wrapper.find('nav').exists()).toBe(false); expect(wrapper.findComponent({ name: 'ProjectResourcePoolSettings' }).exists()).toBe(false); wrapper.unmount()
  })
  it('resources 插槽内容仅随资源分组显示，默认回退与其他分组下隐藏', async () => {
    const wrapper = create({}, { slots: { resources: () => h('div', { 'data-test': 'resources-extra' }, 'extra') } })
    const panel = wrapper.get('[data-test="resources-extra"]').element.closest('.project-settings__form')!
    expect(panel.getAttribute('style') ?? '').toContain('display: none')
    await state.push({ query: { tab: 'settings', settingsGroup: 'resources' } }); await flushPromises()
    expect(panel.getAttribute('style') ?? '').not.toContain('display: none')
    await state.push({ query: { tab: 'settings', settingsGroup: 'integrations' } }); await flushPromises()
    expect(panel.getAttribute('style') ?? '').toContain('display: none')
    wrapper.unmount()
  })
  it('脏草稿切换取消保留原分组，接受后只确认一次', async () => {
    state.dirty = true; state.confirm.mockResolvedValueOnce(false); const wrapper = create()
    await wrapper.findAll('button')[0]!.trigger('click'); await flushPromises(); expect(state.applied).not.toHaveBeenCalled(); expect(wrapper.findComponent({ name: 'ProjectNotificationPreferences' }).props('active')).toBe(true)
    await wrapper.findAll('button')[0]!.trigger('click'); await flushPromises(); expect(state.applied).toHaveBeenCalledTimes(1); expect(state.confirm).toHaveBeenCalledTimes(2); wrapper.unmount()
  })
  it.each(['project', 'permission', 'active', 'unmount'])('确认中%s变更/ABA失效旧意图，重复点击不再确认', async kind => {
    state.dirty = true; let resolve!: (value: boolean) => void; state.confirm.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const wrapper = create(); await wrapper.findAll('button')[0]!.trigger('click'); await wrapper.findAll('button')[2]!.trigger('click'); expect(state.confirm).toHaveBeenCalledTimes(1)
    if (kind === 'project') { await wrapper.setProps({ projectId: 'f0050000-0000-4000-8000-000000000099' }); await wrapper.setProps({ projectId }) }
    if (kind === 'permission') { await wrapper.setProps({ projectReadable: false }); await wrapper.setProps({ projectReadable: true }) }
    if (kind === 'active') { await wrapper.setProps({ active: false }); await wrapper.setProps({ active: true }) }
    if (kind === 'unmount') wrapper.unmount()
    resolve(true); await flushPromises(); expect(state.applied).not.toHaveBeenCalled(); if (kind !== 'unmount') wrapper.unmount()
  })
  it('前进后退通过同一路由守卫，不绕过草稿确认', async () => {
    state.dirty = true; state.confirm.mockResolvedValueOnce(false); const wrapper = create()
    await state.push({ query: { tab: 'settings', settingsGroup: 'integrations' } }); await flushPromises()
    expect(state.applied).not.toHaveBeenCalled(); expect(wrapper.findComponent({ name: 'ProjectNotificationPreferences' }).props('active')).toBe(true)
    await state.push({ query: { tab: 'settings', settingsGroup: 'integrations' } }); await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectWebhookSettings' }).props('active')).toBe(true); wrapper.unmount()
  })
  it('离开页面的路由守卫也保护草稿', async () => {
    state.dirty = true; state.confirm.mockResolvedValueOnce(false); const wrapper = create()
    expect(await state.leaveGuard!({ path: '/other', query: {} }, state.route!)).toBe(false); wrapper.unmount()
  })
  it('项目加载时不挂载表单，不显示伪无权限字段', () => {
    const wrapper = create({ loading: true, projectReadable: false })
    expect(wrapper.findComponent({ name: 'ProjectNotificationPreferences' }).exists()).toBe(false); expect(wrapper.findAll('button').every(button => button.attributes('disabled') !== undefined)).toBe(true); wrapper.unmount()
  })
})

describe('插件项目设置扩展', () => {
  const plugin = defineComponent({ props: ['projectId', 'active', 'embedded'], setup(props) { return () => h('p', { 'data-test': 'extension-panel' }, String(props.projectId)) } })
  const component = { plugin_id: 'example', component_name: 'TestConnectorSettings', entry_file: 'TestConnectorSettings.vue', required_permission: 'plugin.example.read', props: { training_project_settings_group: 'example-connector', training_project_settings_label: '外部连接', training_project_settings_icon: 'mdi-connection' } }
  it('通过插件元数据恢复深链接，对应项目切换后重新挂载，离开设置则卸载', async () => {
    const listComponents = vi.fn().mockResolvedValue([component, { ...component, props: {} }])
    const loadComponent = vi.fn().mockResolvedValue(plugin)
    state.route!.query.settingsGroup = 'example-connector'
    const wrapper = create({}, { global: { stubs, provide: { pluginFrontendHost: { listComponents, loadComponent } } } })
    await flushPromises()
    expect(listComponents).toHaveBeenCalledWith('widget')
    expect(loadComponent).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-test="extension-panel"]').text()).toBe(projectId)
    const nextProject = 'f0050000-0000-4000-8000-000000000099'
    await wrapper.setProps({ projectId: nextProject }); await flushPromises()
    expect(wrapper.get('[data-test="extension-panel"]').text()).toBe(nextProject)
    await wrapper.setProps({ active: false }); await flushPromises()
    expect(wrapper.find('[data-test="extension-panel"]').exists()).toBe(false)
    wrapper.unmount()
  })
  it('拒绝无权限组件及迟到的跨项目读取', async () => {
    state.route!.query.settingsGroup = 'example-connector'
    state.allowed = false
    const listComponents = vi.fn().mockResolvedValue([component])
    const loadComponent = vi.fn().mockResolvedValue(plugin)
    const wrapper = create({}, { global: { stubs, provide: { pluginFrontendHost: { listComponents, loadComponent } } } })
    await flushPromises()
    expect(loadComponent).not.toHaveBeenCalled()
    expect(wrapper.find('[data-test="extension-panel"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('外部连接')
    wrapper.unmount()
  })
})
