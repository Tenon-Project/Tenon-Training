import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterEach, describe, expect, it, vi } from 'vitest'
import PipelineListToolbar from '../../../frontend/components/PipelineListToolbar.vue'
import zh from '../../../frontend/i18n/zh-CN.json'

afterEach(() => vi.unstubAllGlobals())
function translate(key: string): string {
  let value: unknown = zh
  for (const part of key.split('.')) value = value && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined
  return typeof value === 'string' ? value : key
}
async function render(width = 390, state = 'all') {
  vi.stubGlobal('visualViewport', undefined)
  vi.stubGlobal('innerWidth', width)
  const vuetify = createVuetify({ components }); vuetify.display.width.value = width
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(PipelineListToolbar, {
    search: '', state, trigger: 'all', owner: 'all', loading: false,
    stateOptions: [{ title: '全部状态', value: 'all' }, { title: '待配置', value: 'pending_config' }],
    triggerOptions: [{ title: '全部触发方式', value: 'all' }], ownerOptions: [{ title: '全部负责人', value: 'all' }],
  }) }) }), { global: { plugins: [vuetify], stubs: { VExpandTransition: false }, provide: { pluginSDK: { i18n: translate } } } })
  await flushPromises()
  return { wrapper, toolbar: wrapper.getComponent(PipelineListToolbar) }
}
describe('流水线紧凑筛选工具栏', () => {
  it('手机默认收起筛选，实际点击后可展开和收起', async () => {
    const { wrapper } = await render()
    expect(wrapper.get('[aria-label="筛选流水线"]').attributes('aria-expanded')).toBe('false')
    await wrapper.get('[aria-label="筛选流水线"]').trigger('click')
    expect(wrapper.get('[aria-label="筛选流水线"]').attributes('aria-expanded')).toBe('true')
    await wrapper.get('[aria-label="筛选流水线"]').trigger('click')
    expect(wrapper.get('[aria-label="筛选流水线"]').attributes('aria-expanded')).toBe('false')
    wrapper.unmount()
  })
  it('保留三个真实筛选与重置事件', async () => {
    const { wrapper, toolbar } = await render(390, 'pending_config')
    toolbar.findAllComponents(components.VSelect)[0]!.vm.$emit('update:modelValue', 'pending_config')
    expect(toolbar.emitted('update:state')).toEqual([['pending_config']])
    await wrapper.get('[aria-label="筛选流水线"]').trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '重置筛选')!.trigger('click')
    expect(toolbar.emitted('update:state')?.at(-1)).toEqual(['all'])
    expect(toolbar.emitted('update:trigger')).toEqual([['all']])
    expect(toolbar.emitted('update:owner')).toEqual([['all']])
    wrapper.unmount()
  })
  it('搜索清空 null 归一为空串，仅保留一处刷新', async () => {
    const { wrapper, toolbar } = await render()
    toolbar.getComponent(components.VTextField).vm.$emit('update:modelValue', null)
    expect(toolbar.emitted('update:search')).toEqual([['']])
    expect(wrapper.findAll('[aria-label="刷新"]')).toHaveLength(1)
    await wrapper.get('[aria-label="刷新"]').trigger('click')
    expect(toolbar.emitted('refresh')).toEqual([[]])
    wrapper.unmount()
  })
  it('桌面三个筛选直接可见，不显示移动筛选按钮', async () => {
    const { wrapper } = await render(1280)
    expect(wrapper.find('[aria-label="筛选流水线"]').exists()).toBe(false)
    expect(wrapper.get('.pipeline-list-toolbar__filters').isVisible()).toBe(true)
    expect(wrapper.findAllComponents(components.VSelect)).toHaveLength(3)
    wrapper.unmount()
  })
})
