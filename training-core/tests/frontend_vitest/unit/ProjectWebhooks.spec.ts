import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectWebhookActions from '../../../frontend/components/ProjectWebhookActions.vue'
import ProjectWebhookDetailPanel from '../../../frontend/components/ProjectWebhookDetailPanel.vue'
import ProjectWebhookSettings from '../../../frontend/components/ProjectWebhookSettings.vue'
const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('vuetify', () => ({ useDisplay: () => ({ width: { value: 390 } }) }))
vi.mock('../../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: () => null, useTrainingApi: () => ({ confirm: vi.fn(), showSuccess: vi.fn(), apiCall: (fn: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => fn({ get, post }) }) }))
vi.mock('../../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
vi.mock('@tenon/plugin-ui', () => ({ PluginSheetHandle: { name: 'PluginSheetHandle', template: '<button class="handle" @click="$emit(\'close\')" />' }, PluginExpandableTitle: { name: 'PluginExpandableTitle', props: ['title', 'collapsible'], template: '<h2>{{ title }}</h2>' } }))
const passthrough = { template: '<div><slot /></div>' }
const stubs = { VBtn: { props: ['disabled', 'icon'], template: '<button :disabled="disabled"><slot /></button>' }, VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' }, VList: passthrough, VListItem: { props: ['disabled', 'title'], template: '<button :disabled="disabled">{{ title }}</button>' }, VChip: passthrough, VIcon: true, VProgressLinear: passthrough, VAlert: passthrough, VForm: { methods: { resetValidation() {} }, template: '<form><slot /></form>' }, VRow: passthrough, VCol: passthrough, VTextField: true, VSelect: true, VSwitch: true, VDataTable: { name: 'VDataTable', props: ['hideDefaultFooter', 'itemsPerPage'], template: '<div><slot /></div>' }, VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }, VCard: passthrough, VCardTitle: passthrough, VCardText: passthrough, VCardActions: passthrough, VDivider: true, VSpacer: true }
const projectId = 'f0050000-0000-4000-8000-000000000001'
const item = { id: 'f0050000-0000-4000-8000-000000000002', project_id: projectId, name: 'Webhook', url: 'https://example.com/hook', events: ['job.failed'], enabled: false, created_by_id: 1, created_at: null, updated_at: null, last_delivered_at: null, last_error: '', failure_count: 0, dlq_at: null }
beforeEach(() => { get.mockReset().mockResolvedValue({ list: [item] }); post.mockReset() })
const fields = { name: 'VTextField', props: ['modelValue'], template: '<input :value="modelValue" />' }
describe('Webhook列表与详情接线', () => {
  it('详情/删除直接emit，启停在更多内，禁用状态保持', async () => {
    const wrapper = mount(ProjectWebhookActions, { props: { enabled: false, disabled: false }, global: { stubs } })
    const buttons = wrapper.findAll('button'); await buttons[0]!.trigger('click'); await buttons[1]!.trigger('click'); await buttons[3]!.trigger('click')
    expect(wrapper.emitted('details')).toEqual([[]]); expect(wrapper.emitted('remove')).toEqual([[]]); expect(wrapper.emitted('toggle')).toEqual([[]])
    await wrapper.setProps({ disabled: true }); expect(wrapper.findAll('button').every(button => button.attributes('disabled') !== undefined)).toBe(true); wrapper.unmount()
  })
  it('共用手柄可关闭、标题可折叠，所有投递事实保留', async () => {
    const wrapper = mount(ProjectWebhookDetailPanel, { props: { item, mobile: true }, global: { stubs } })
    expect(wrapper.findComponent({ name: 'PluginExpandableTitle' }).props('collapsible')).toBe('')
    expect(wrapper.text()).toContain('headers.lastDelivered'); expect(wrapper.text()).toContain('headers.failureCount'); expect(wrapper.text()).toContain('headers.dlqAt'); expect(wrapper.text()).toContain('headers.error')
    await wrapper.find('.handle').trigger('click'); expect(wrapper.emitted('close')).toEqual([[]]); wrapper.unmount()
  })
  it('创建表单只在弹窗显示，空字段不能提交，取消返回列表', async () => {
    const wrapper = mount(ProjectWebhookSettings, { props: { projectId, ready: true, active: true }, global: { stubs } }); await flushPromises()
    expect(wrapper.find('form').exists()).toBe(false)
    const create = wrapper.find('[aria-label="training_core.projectDetail.webhooks.actions.create"]')
    await create.trigger('click'); expect(wrapper.find('form').exists()).toBe(true)
    expect(wrapper.findAll('button').at(-1)!.attributes('disabled')).toBeDefined()
    const cancel = wrapper.findAll('button').find(button => button.text() === 'training_core.common.actions.cancel')!
    await cancel.trigger('click'); expect(wrapper.find('form').exists()).toBe(false); expect(post).not.toHaveBeenCalled(); wrapper.unmount()
    get.mockRejectedValue(new Error('Offline')); const failed = mount(ProjectWebhookSettings, { props: { projectId, ready: true, active: true }, global: { stubs } }); await flushPromises()
    expect(failed.text()).toContain('errors.loadFailed'); expect(failed.find('form').exists()).toBe(false); failed.unmount()
  })
  it('一页不显示闲置分页，多页仍保留分页与页长选择', async () => {
    const wrapper = mount(ProjectWebhookSettings, { props: { projectId, ready: true, active: true }, global: { stubs } }); await flushPromises()
    expect(wrapper.findComponent({ name: 'VDataTable' }).props('hideDefaultFooter')).toBe(true); wrapper.unmount()
    get.mockResolvedValue({ list: Array.from({ length: 11 }, (_, index) => ({ ...item, id: `f0050000-0000-4000-8000-${(index + 2).toString().padStart(12, '0')}` })) })
    const many = mount(ProjectWebhookSettings, { props: { projectId, ready: true, active: true }, global: { stubs } }); await flushPromises()
    const table = many.findComponent({ name: 'VDataTable' }); expect(table.props('hideDefaultFooter')).toBe(false)
    table.vm.$emit('update:itemsPerPage', 25); await flushPromises(); expect(table.props('hideDefaultFooter')).toBe(false); many.unmount()
  })
  it('创建失败保留弹窗和草稿，成功关闭，撤权同步关闭', async () => {
    const wrapper = mount(ProjectWebhookSettings, { props: { projectId, ready: true, active: true }, global: { stubs: { ...stubs, VTextField: fields } } }); await flushPromises()
    await wrapper.find('[aria-label="training_core.projectDetail.webhooks.actions.create"]').trigger('click')
    const inputs = wrapper.findAllComponents({ name: 'VTextField' })
    inputs[0]!.vm.$emit('update:modelValue', 'New webhook'); inputs[1]!.vm.$emit('update:modelValue', item.url); await flushPromises()
    post.mockRejectedValueOnce(new Error('Offline'))
    const submit = () => wrapper.findAll('button').find(button => button.text() === 'training_core.projectDetail.webhooks.actions.create')!
    await submit().trigger('click'); await flushPromises()
    expect(wrapper.find('form').exists()).toBe(true); expect(wrapper.text()).toContain('errors.writeFailed'); expect(inputs[0]!.props('modelValue')).toBe('New webhook')
    post.mockResolvedValueOnce({ ...item, id: 'f0050000-0000-4000-8000-000000000003', name: 'New webhook', enabled: true })
    await submit().trigger('click'); await flushPromises(); expect(wrapper.find('form').exists()).toBe(false)
    await wrapper.find('[aria-label="training_core.projectDetail.webhooks.actions.create"]').trigger('click'); expect(wrapper.find('form').exists()).toBe(true)
    await wrapper.setProps({ ready: false }); expect(wrapper.find('form').exists()).toBe(false); wrapper.unmount()
  })
})
