import { flushPromises, mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import ExperimentDetailHeader from '../../../frontend/components/ExperimentDetailHeader.vue'
import { parseExperimentDetail } from '../../../frontend/composables/experimentDetailParsers.ts'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())
const experiment = parseExperimentDetail({ id: 'f0050000-0000-4000-8000-000000000001', project_id: 'f0050000-0000-4000-8000-000000000002', name: 'LongExperimentName'.repeat(10), description: 'Classification', created_by_id: 1 }, 'f0050000-0000-4000-8000-000000000001')
function render(canDelete: boolean, canSubmit: boolean) {
  return mount(ExperimentDetailHeader, { props: { experiment, loading: false, failed: false, deleting: false, canReadJobs: true, canDelete, canSubmit, createdAt: '2026/10/10', sources: [], status: { color: 'error', icon: 'mdi-alert-circle', label: 'Failed' } }, global: { plugins: [createVuetify({ components })] } })
}
describe('实验页头动作层级与权限', () => {
  it('长标题复用展开控件，切换同名资源恢复折叠', async () => {
    const wrapper = render(false, false)
    expect(wrapper.get('h1 button').attributes('aria-expanded')).toBe('false')
    await wrapper.get('h1 button').trigger('click')
    expect(wrapper.get('h1 button').attributes('aria-expanded')).toBe('true')
    await wrapper.setProps({ experiment: { ...experiment, id: 'f0050000-0000-4000-8000-000000000003' } })
    expect(wrapper.get('h1 button').attributes('aria-expanded')).toBe('false')
    wrapper.unmount()
  })
  it('只读保留返回和刷新，不显示写操作或空更多', async () => {
    const wrapper = render(false, false)
    expect(wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    expect(wrapper.find('[data-help-id="training.experiment.submit-job"]').exists()).toBe(false)
    await wrapper.get('[aria-label="刷新"]').trigger('click')
    expect(wrapper.emitted('refresh')).toHaveLength(1)
    expect(wrapper.get('h1').text()).toBe(experiment.name)
    wrapper.unmount()
  })
  it('主提交保留，删除进入更多且只发原确认事件', async () => {
    const wrapper = render(true, true)
    expect(wrapper.find('[data-help-id="training.experiment.submit-job"]').exists()).toBe(true)
    await wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    const action = wrapper.findComponent(components.VListItem)
    expect(action.props('title')).toBe('删除实验')
    action.vm.$emit('click')
    expect(wrapper.emitted('delete')).toHaveLength(1)
    wrapper.unmount()
  })
  it('当前读取失败时禁止提交和更多', async () => {
    const wrapper = render(true, true)
    await wrapper.setProps({ failed: true })
    expect(wrapper.get('[data-help-id="training.experiment.submit-job"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-label="更多操作"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})
