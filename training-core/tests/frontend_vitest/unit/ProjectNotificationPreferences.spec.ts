import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectNotificationPreferences from '../../../frontend/components/ProjectNotificationPreferences.vue'

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('../../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ showSuccess: vi.fn(), apiCall: (request: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => request({ get, post }) }) }))
vi.mock('../../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
const stubs = { VBtn: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' }, VProgressLinear: { template: '<div class="progress" />' }, VAlert: { template: '<div class="alert"><slot /></div>' }, VForm: { template: '<form><slot /></form>' }, VRow: { template: '<div><slot /></div>' }, VCol: { template: '<div><slot /></div>' }, VSwitch: true, VSelect: true, VTextField: true }
const projectId = 'f0050000-0000-4000-8000-000000000001'
const prefs = { id: 'f0050000-0000-4000-8000-000000000002', project_id: projectId, user_id: 1, enabled: true, channels: ['site'], alert_types: [], quiet_hours: {}, rate_limit_seconds: 300, muted_until: null }
const create = () => mount(ProjectNotificationPreferences, { props: { projectId, ready: true, active: true }, global: { stubs } })
beforeEach(() => { get.mockReset(); post.mockReset() })
describe('个人通知偏好表单反馈', () => {
  it('读取中显示进度、保存禁用且没有默认表单', () => {
    get.mockImplementation(() => new Promise(() => {})); const wrapper = create()
    expect(wrapper.find('.progress').exists()).toBe(true); expect(wrapper.find('button').attributes('disabled')).toBeDefined(); expect(wrapper.find('form').exists()).toBe(false); wrapper.unmount()
  })
  it('读取失败显示局部重试，成功后显示真实表单', async () => {
    get.mockRejectedValueOnce(new Error('Offline')).mockResolvedValueOnce(prefs); const wrapper = create(); await flushPromises()
    expect(wrapper.text()).toContain('notifications.errors.loadFailed'); expect(wrapper.find('form').exists()).toBe(false)
    await wrapper.findAll('button').find(button => button.text() === 'training_core.common.actions.retry')!.trigger('click'); await flushPromises()
    expect(wrapper.find('form').exists()).toBe(true); expect(wrapper.find('button').attributes('disabled')).toBeUndefined(); wrapper.unmount()
  })
  it('403不展示表单或重试，保存失败保留表单与错误提示', async () => {
    get.mockRejectedValueOnce({ status: 403 }); const denied = create(); await flushPromises()
    expect(denied.text()).toContain('notifications.errors.noPermission'); expect(denied.findAll('button')).toHaveLength(1); denied.unmount()
    get.mockResolvedValue(prefs); post.mockRejectedValue(new Error('Offline')); const wrapper = create(); await flushPromises()
    await wrapper.find('button').trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('notifications.errors.saveFailed'); expect(wrapper.find('form').exists()).toBe(true); wrapper.unmount()
  })
})
