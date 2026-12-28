import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, onMounted, onUnmounted, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import { describe, expect, it, vi } from 'vitest'
import TrainingProjectDetail from '@plugin/TrainingProjectDetail.vue'

const first = 'a0050000-0000-4000-8000-000000000001'
const second = 'a0050000-0000-4000-8000-000000000002'

async function render(manage = false) {
  let threshold: string | null = null
  const post = vi.fn(async (_url: string, data: { agent_auto_approve_threshold_gpu_hours: string | null }, _options?: unknown) => { threshold = data.agent_auto_approve_threshold_gpu_hours; return {status:1,data:{id:first,default_resource_pool:null,pool_total_gpu_hours:'100',agent_auto_approve_threshold_gpu_hours:threshold}} })
  const httpPost = (url: string, data: { agent_auto_approve_threshold_gpu_hours: string | null }, options?: unknown) =>
    url.endsWith('/telemetry-stream-ticket') ? Promise.resolve({ status: 1, data: {} }) : post(url, data, options)
  const counts = { dataset: 0, environment: 0, removed: 0 }
  const allowed = ref(true)
  const Dataset = defineComponent({ name: 'TrainingDatasetList', setup() {
    const draft = ref('')
    onMounted(() => { counts.dataset++ })
    onUnmounted(() => { counts.removed++ })
    return () => h('input', { 'data-test': 'cached-dataset-filter', value: draft.value, onInput: (event: Event) => { draft.value = (event.target as HTMLInputElement).value } })
  } })
  const Environment = defineComponent({ name: 'TrainingEnvPresetList', setup() {
    onMounted(() => { counts.environment++ })
    return () => h('section', { 'data-test': 'cached-environment' })
  } })
  const SettingsPanel = defineComponent({ name: 'ProjectSettingsPanel', setup(_, { slots }) {
    return () => h('div', slots.resources?.({active:true}))
  } })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/plugins/training-core/projects/:projectId', component: TrainingProjectDetail }] })
  await router.push(`/plugins/training-core/projects/${first}?tab=datasets`)
  await router.isReady()
  const get = vi.fn(async (url: string) => {
    const projectId = url.includes(second) ? second : first
    if (url.endsWith(`/projects/${projectId}`)) return { status: 1, data: { id: projectId, name: projectId, can_manage_project: manage, default_resource_pool:null, pool_total_gpu_hours:'100', pool_used_gpu_hours:'0', pool_reserved_gpu_hours:'0', pool_remaining_gpu_hours:'100', agent_auto_approve_threshold_gpu_hours:threshold } }
    return { status: 1, data: { list: [], total: 0, currentPage: 1, maxPage: 0, pageSize: 200 } }
  })
  const wrapper = mount(TrainingProjectDetail, { global: {
    plugins: [router, createVuetify()],
    provide: { httpClient: { get, post: httpPost }, pluginFrontendHost: { hasPermission: (permission: string) =>
      (manage && ['plugin.training-core.project.admin', 'plugin.training-core.project.write'].includes(permission)) ||
      permission === 'plugin.training-core.project.read' || permission === 'plugin.training-core.env.read' || (allowed.value && permission === 'plugin.training-core.dataset.read') } },
    stubs: { ProjectDetailHero: true, ProjectOverview: true, ProjectToolsMenu: true, ProjectActivityTable: true,
      TrainingDatasetList: Dataset, TrainingEnvPresetList: Environment, ProjectSettingsPanel: SettingsPanel, ProjectMembers: true, ProjectCodeWorkspace: true },
  } })
  await flushPromises()
  return { wrapper, router, counts, allowed, post }
}

describe('项目 Tab 缓存与作用域', () => {
  it('管理员可以把自动审批阈值改为零或清空', async () => {
    const { wrapper, router, post } = await render(true)
    await router.push({ query: { tab: 'settings', settingsGroup: 'resources' } })
    await flushPromises()
    const field = wrapper.get('[data-test="project-agent-threshold"] input')
    const submit = () => wrapper.get('[data-test="training-pool-save"]').element.closest('form')!.dispatchEvent(new Event('submit', { cancelable: true }))
    await field.setValue('-1')
    submit()
    expect(post).not.toHaveBeenCalled()
    await field.setValue('0')
    submit()
    submit()
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith(expect.stringContaining(first + '/resource-settings'), { expected_agent_threshold: null, agent_auto_approve_threshold_gpu_hours: '0' }, expect.objectContaining({ suppressErrorToast: true }))
    await field.setValue('')
    submit()
    await flushPromises()
    expect(post).toHaveBeenLastCalledWith(expect.any(String), { expected_agent_threshold: '0', agent_auto_approve_threshold_gpu_hours: null }, expect.objectContaining({ suppressErrorToast: true }))
    wrapper.unmount()
  })

  it('只读用户看不到自动审批编辑框', async () => {
    const { wrapper, router } = await render()
    await router.push({ query: { tab: 'settings' } })
    await flushPromises()
    expect(wrapper.find('[data-test="project-agent-threshold"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('首次访问再挂载，往返不销毁列表或丢弃筛选输入', async () => {
    const { wrapper, router, counts } = await render()
    expect(counts).toEqual({ dataset: 1, environment: 0, removed: 0 })
    await wrapper.get('[data-test="cached-dataset-filter"]').setValue('已选择的筛选')
    await router.push({ query: { tab: 'env-presets' } }); await flushPromises()
    expect(counts).toEqual({ dataset: 1, environment: 1, removed: 0 })
    expect(wrapper.get('[data-test="cached-dataset-filter"]').element.closest('.v-window-item')?.getAttribute('style')).toContain('display: none')
    await router.push({ query: { tab: 'datasets' } }); await flushPromises()
    expect(counts).toEqual({ dataset: 1, environment: 1, removed: 0 })
    expect((wrapper.get('[data-test="cached-dataset-filter"]').element as HTMLInputElement).value).toBe('已选择的筛选')
    wrapper.unmount()
  })

  it('切换项目丢弃旧面板，撤销权限移除缓存内容', async () => {
    const { wrapper, router, counts, allowed } = await render()
    await wrapper.get('[data-test="cached-dataset-filter"]').setValue('旧项目筛选')
    await router.push(`/plugins/training-core/projects/${second}?tab=datasets`); await flushPromises()
    expect(counts.dataset).toBe(2)
    expect(counts.removed).toBe(1)
    expect((wrapper.get('[data-test="cached-dataset-filter"]').element as HTMLInputElement).value).toBe('')
    allowed.value = false; await flushPromises()
    expect(wrapper.find('[data-test="cached-dataset-filter"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
