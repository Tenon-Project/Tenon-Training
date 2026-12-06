import { mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import JobDetailHeader from '../../frontend/components/JobDetailHeader.vue'
import zhCN from '../../frontend/i18n/zh-CN.json'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())
function render(write = false) {
  return mount(JobDetailHeader, {
    props: { jobId: 'job-1', name: 'LongTrainingTask'.repeat(12), state: 'failed', archived: false, submittedAt: '2026/10/18', duration: '2m', canStop: false, canRetry: write, canClone: write, canArchive: write, stopping: false, retrying: false, archiving: false },
    global: { plugins: [createVuetify({ components })], provide: { pluginSDK: { i18n: (key: string) => {
      const value = key.split('.').reduce<unknown>((value, part) => value && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined, zhCN)
      return typeof value === 'string' ? value : key
    } } } },
  })
}
describe('任务详情页头', () => {
  it('克隆提交中禁用重试与更多入口', async () => {
    const wrapper = render(true)
    await wrapper.setProps({ cloning: true })
    const retry = wrapper.findAllComponents(components.VBtn).find(button => button.text() === '重试')!
    expect(retry.props('disabled')).toBe(true)
    expect(wrapper.get('[aria-label="更多操作"]').attributes('disabled')).toBeDefined()
    await retry.trigger('click')
    expect(wrapper.emitted('retry')).toBeUndefined()
    wrapper.unmount()
  })
  it('只读保留任务状态、时间与返回，不显示空更多', async () => {
    const wrapper = render()
    expect(wrapper.text()).toContain('失败')
    expect(wrapper.text()).toContain('2026/10/18')
    expect(wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    await wrapper.get('[aria-label="返回"]').trigger('click')
    expect(wrapper.emitted('back')).toHaveLength(1)
    wrapper.unmount()
  })
  it('默认单行标题可展开，切换任务恢复折叠', async () => {
    const wrapper = render()
    expect(wrapper.get('h1 button').attributes('aria-expanded')).toBe('false')
    await wrapper.get('h1 button').trigger('click')
    expect(wrapper.get('h1 button').attributes('aria-expanded')).toBe('true')
    await wrapper.setProps({ jobId: 'job-2' })
    expect(wrapper.get('h1 button').attributes('aria-expanded')).toBe('false')
    wrapper.unmount()
  })
  it('重试直接展示且位于更多操作左侧，克隆和归档仅在更多中并发出原动作事件', async () => {
    const wrapper = render(true)
    const primaryButtons = wrapper.findAll('.job-detail-header__primary button')
    expect(primaryButtons.length).toBe(2)
    expect(primaryButtons[0]!.text()).toBe('重试')
    expect(primaryButtons[1]!.attributes('aria-label')).toBe('更多操作')
    const retry = wrapper.findAllComponents(components.VBtn).find(button => button.text() === '重试')!
    await retry.trigger('click')
    expect(wrapper.emitted('retry')).toHaveLength(1)
    expect(wrapper.findAllComponents(components.VBtn).some(button => button.text() === '克隆')).toBe(false)
    await wrapper.get('[aria-label="更多操作"]').trigger('click')
    const items = wrapper.findAllComponents(components.VListItem)
    expect(items.map(item => item.props('title'))).toEqual(['克隆', '从实验列表移除'])
    items[0]!.vm.$emit('click')
    items[1]!.vm.$emit('click')
    expect(wrapper.emitted('clone')).toHaveLength(1)
    expect(wrapper.emitted('archive')).toHaveLength(1)
    await wrapper.setProps({ retrying: true })
    items[0]!.vm.$emit('click')
    items[1]!.vm.$emit('click')
    expect(wrapper.emitted('clone')).toHaveLength(1)
    expect(wrapper.emitted('archive')).toHaveLength(1)
    await wrapper.setProps({ retrying: false, canClone: false, canArchive: false, canRetry: false })
    expect(wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    expect(wrapper.findAllComponents(components.VBtn).some(button => button.text() === '重试')).toBe(false)
    wrapper.unmount()
  })
  it('运行中停止仍走确认事件，写入期间阻止重复触发', async () => {
    const wrapper = render()
    await wrapper.setProps({ canStop: true, state: 'running' })
    await wrapper.get('[data-help-id="training.job.stop"]').trigger('click')
    expect(wrapper.emitted('stop')).toHaveLength(1)
    await wrapper.setProps({ stopping: true })
    expect(wrapper.get('[data-help-id="training.job.stop"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[data-help-id="training.job.stop"]').trigger('click')
    expect(wrapper.emitted('stop')).toHaveLength(1)
    wrapper.unmount()
  })
})
