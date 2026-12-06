import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectSecretActions from '../../../frontend/components/ProjectSecretActions.vue'
import ProjectSecretSettings from '../../../frontend/components/ProjectSecretSettings.vue'
import ProjectSecretDetailPanel from '../../../frontend/components/ProjectSecretDetailPanel.vue'
const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('vuetify', () => ({ useDisplay: () => ({ width: { value: 390 } }) }))
vi.mock('../../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: () => null, useTrainingApi: () => ({ confirm: vi.fn(), showSuccess: vi.fn(), showError: vi.fn(), apiCall: (fn: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => fn({ get, post }) }) }))
vi.mock('../../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
vi.mock('@tenon/plugin-ui', () => ({ PluginSheetHandle: { template: '<button class="handle" @click="$emit(\'close\')" />' }, PluginExpandableTitle: { props: ['title'], template: '<h2>{{ title }}</h2>' } }))
const pass = { template: '<div><slot /></div>' }
const fields = { name: 'VTextField', props: ['modelValue', 'type'], template: '<input :type="type || \'text\'" :value="modelValue" />' }
const stubs = { VBtn: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' }, VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' }, VList: pass, VListItem: { props: ['disabled', 'title'], template: '<button :disabled="disabled">{{ title }}</button>' }, VChip: pass, VIcon: true, VSelect: true, VProgressLinear: pass, VAlert: pass, VDataTable: pass, VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }, VCard: pass, VCardTitle: pass, VCardText: pass, VCardActions: pass, VTextField: fields, VTextarea: true, VForm: { template: '<form><slot /></form>' }, VDivider: true, VSpacer: true }
const projectId = 'f0050000-0000-4000-8000-000000000001'
const row = { id: 'f0050000-0000-4000-8000-000000000002', project_id: projectId, name: 'API_TOKEN', description: 'Credential reference', host_secret_ref: `plugin-secret://training-core/project-${projectId}/API_TOKEN`, masked_value: 'hidden-prefix****suffix', metadata: {}, expires_at: null, revoked_at: null, last_used_at: null, created_by_id: 1, updated_by_id: 1, created_at: '2026-10-11T00:00:00Z', updated_at: '2026-10-11T00:00:00Z', version: 0 }
const create = (canManage = true) => mount(ProjectSecretSettings, { props: { projectId, ready: true, active: true, canManage }, global: { stubs } })
beforeEach(() => { get.mockReset().mockResolvedValue({ list: [row] }); post.mockReset() })
describe('Secret列表与敏感输入接线', () => {
  it('只读动作只有详情与更多复制引用，管理员删除直接显示', async () => {
    const wrapper = mount(ProjectSecretActions, { props: { disabled: false, canManage: false }, global: { stubs } })
    expect(wrapper.findAll('button')).toHaveLength(3); await wrapper.findAll('button')[0]!.trigger('click'); await wrapper.findAll('button')[2]!.trigger('click')
    expect(wrapper.emitted('details')).toEqual([[]]); expect(wrapper.emitted('copy')).toEqual([[]]); expect(wrapper.emitted('remove')).toBeUndefined()
    await wrapper.setProps({ canManage: true }); expect(wrapper.findAll('button')).toHaveLength(4); wrapper.unmount()
  })
  it('详情不渲染脱敏片段/明文/原始引用，手柄可以关闭', async () => {
    const wrapper = mount(ProjectSecretDetailPanel, { props: { item: { ...row, value: 'plaintext-not-rendered' }, mobile: true }, global: { stubs } })
    expect(wrapper.text()).not.toContain(row.masked_value); expect(wrapper.text()).not.toContain('plaintext-not-rendered'); expect(wrapper.text()).not.toContain('plugin-secret://')
    expect(wrapper.text()).toContain('headers.expiresAt'); expect(wrapper.text()).toContain('headers.updatedAt')
    await wrapper.find('.handle').trigger('click'); expect(wrapper.emitted('close')).toEqual([[]]); wrapper.unmount()
  })
  it('创建输入遮蔽，取消清空值后重新打开不恢复', async () => {
    const wrapper = create(); await flushPromises(); expect(wrapper.find('form').exists()).toBe(false)
    const open = () => wrapper.find('[aria-label="training_core.projectDetail.secrets.actions.create"]')
    await open().trigger('click'); const inputs = wrapper.findAllComponents({ name: 'VTextField' })
    inputs[0]!.vm.$emit('update:modelValue', row.name); inputs[1]!.vm.$emit('update:modelValue', 'dummy-secret'); await flushPromises()
    expect(wrapper.find('input[type="password"]').exists()).toBe(true); expect(wrapper.text()).not.toContain('dummy-secret')
    await wrapper.findAll('button').find(button => button.text() === 'training_core.common.actions.cancel')!.trigger('click')
    await open().trigger('click'); expect(wrapper.findAllComponents({ name: 'VTextField' })[1]!.props('modelValue')).toBe(''); wrapper.unmount()
  })
  it('失败保弹窗，成功关闭；撤权关闭后恢复不保留值', async () => {
    const wrapper = create(); await flushPromises(); const open = () => wrapper.find('[aria-label="training_core.projectDetail.secrets.actions.create"]')
    await open().trigger('click'); const inputs = wrapper.findAllComponents({ name: 'VTextField' })
    inputs[0]!.vm.$emit('update:modelValue', row.name); inputs[1]!.vm.$emit('update:modelValue', 'dummy-secret'); await flushPromises()
    const submit = () => wrapper.findAll('button').find(button => button.text() === 'training_core.projectDetail.secrets.actions.create')!
    post.mockRejectedValueOnce(new Error('Offline')); await submit().trigger('click'); await flushPromises(); expect(wrapper.find('form').exists()).toBe(true); expect(wrapper.text()).toContain('errors.writeFailed')
    post.mockResolvedValueOnce(row); await submit().trigger('click'); await flushPromises(); expect(wrapper.find('form').exists()).toBe(false)
    await open().trigger('click'); wrapper.findAllComponents({ name: 'VTextField' })[1]!.vm.$emit('update:modelValue', 'dummy-secret'); await flushPromises()
    await wrapper.setProps({ canManage: false }); expect(wrapper.find('form').exists()).toBe(false); await wrapper.setProps({ canManage: true }); await flushPromises(); await open().trigger('click'); expect(wrapper.findAllComponents({ name: 'VTextField' })[1]!.props('modelValue')).toBe(''); wrapper.unmount()
  })
  it('无管理权限没有新增入口，读取失败不展示空列表或输入', async () => {
    const reader = create(false); await flushPromises(); expect(reader.find('[aria-label="training_core.projectDetail.secrets.actions.create"]').exists()).toBe(false); reader.unmount()
    get.mockRejectedValue(new Error('Offline')); const failed = create(); await flushPromises(); expect(failed.text()).toContain('errors.loadFailed'); expect(failed.find('form').exists()).toBe(false); failed.unmount()
  })
})
