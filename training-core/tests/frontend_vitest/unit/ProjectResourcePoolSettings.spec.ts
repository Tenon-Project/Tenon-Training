import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectResourcePoolSettings from '@plugin/components/ProjectResourcePoolSettings.vue'
const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@plugin/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ showSuccess: vi.fn(), apiCall: (request: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => request({ get, post }) }) }))
vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
const projectId = 'f0050000-0000-4000-8000-000000000001'
const stubs = { VBtn: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' }, VProgressLinear: { template: '<div class="progress" />' }, VAlert: { template: '<div><slot /></div>' }, VRow: { template: '<div><slot /></div>' }, VCol: { template: '<div><slot /></div>' }, VSelect: { name: 'VSelect', props: ['items', 'itemProps'], template: '<div class="selector" />' } }
const create = (binding: { slug: string; name: string } | null = null) => mount(ProjectResourcePoolSettings, { props: { projectId, ready: true, active: true, binding }, global: { stubs } })
beforeEach(() => { get.mockReset().mockImplementation(async (url: string) => url.includes('resource-pool-options') ? { list: [] } : { id: projectId, default_resource_pool: null }); post.mockReset() })
describe('项目资源池设置反馈', () => {
  it('按选择顺序保存多个资源池', async () => {
    const list = ['b', 'a'].map(slug => ({ slug, name: slug, enabled: true, accelerator_backend: '', vendor: '' }))
    get.mockResolvedValueOnce({ list })
    post.mockResolvedValueOnce({ id: projectId, default_resource_pools: list })
    const wrapper = create()
    await flushPromises()
    wrapper.findComponent({ name: 'VSelect' }).vm.$emit('update:modelValue', ['b', 'a'])
    await flushPromises()
    await wrapper.findAll('button')[1]!.trigger('click')
    await flushPromises()
    expect(post.mock.calls[0][1]).toEqual({ resource_pool_slugs: ['b', 'a'], expected_resource_pool_slugs: [] })
    wrapper.unmount()
  })
  it('加载/失败不当空库存，局部刷新恢复真实空态', async () => {
    get.mockRejectedValueOnce(new Error('Offline')); const wrapper = create()
    expect(wrapper.find('.progress').exists()).toBe(true); await flushPromises()
    expect(wrapper.text()).toContain('resourcePool.errors.loadFailed'); expect(wrapper.text()).not.toContain('resourcePool.empty')
    await wrapper.find('button').trigger('click'); await flushPromises(); expect(wrapper.text()).toContain('resourcePool.empty'); expect(wrapper.findAll('button')[1]!.attributes('disabled')).toBeDefined(); wrapper.unmount()
  })
  it('403显示权限错误且不展示选择器', async () => {
    get.mockRejectedValueOnce({ status: 403 }); const wrapper = create(); await flushPromises()
    expect(wrapper.text()).toContain('resourcePool.errors.noPermission'); expect(wrapper.find('.selector').exists()).toBe(false); wrapper.unmount()
  })
  it('当前已绑定但不在可用库存保留实际名称并标记不可重新选择', async () => {
    const binding = { slug: 'retired', name: 'Retired inventory' }
    get.mockImplementation(async (url: string) => url.includes('resource-pool-options') ? { list: [] } : { id: projectId, default_resource_pool: binding })
    const wrapper = create(binding); await flushPromises()
    const selector = wrapper.findComponent({ name: 'VSelect' })
    expect(selector.props('items')).toEqual([{ ...binding, unavailable: true }]); expect(selector.props('itemProps')({ ...binding, unavailable: true })).toEqual({ disabled: false })
    selector.vm.$emit('update:modelValue', [])
    await flushPromises()
    expect(selector.props('itemProps')({ ...binding, unavailable: true })).toEqual({ disabled: true })
    wrapper.unmount()
  })
})
