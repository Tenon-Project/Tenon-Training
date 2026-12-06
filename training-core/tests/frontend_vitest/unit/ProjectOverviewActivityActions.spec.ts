import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectOverviewActivityActions from '../../../frontend/components/ProjectOverviewActivityActions.vue'
import zh from '../../../frontend/i18n/zh-CN.json'
beforeEach(() => { vi.stubGlobal('visualViewport', undefined) })
afterEach(() => { vi.unstubAllGlobals() })

function translate(key: string): string {
  let value: unknown = zh
  for (const part of key.split('.')) value = value && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined
  return typeof value === 'string' ? value : key
}
function render(kind: 'experiment' | 'job', loading = false, readState: 'available' | 'forbidden' | 'error' = 'available') {
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(ProjectOverviewActivityActions, { kind, loading, readState }) }) }), { global: { plugins: [createVuetify({ components })], provide: { pluginSDK: { i18n: translate } } } })
  return { wrapper, actions: wrapper.getComponent(ProjectOverviewActivityActions) }
}
describe('概览活动卡片操作', () => {
  it.each(['experiment', 'job'] as const)('%s卡片头部只保留查看全部一个跳转，详情入口不在头部', async kind => {
    const { wrapper, actions } = render(kind)
    expect(wrapper.find(`[aria-label="${kind === 'experiment' ? '查看实验详情' : '查看训练详情'}"]`).exists()).toBe(false)
    const allBtn = wrapper.get(`[aria-label="${kind === 'experiment' ? '查看全部实验' : '查看全部任务'}"]`)
    expect(allBtn.text()).toContain(kind === 'experiment' ? '查看全部实验' : '查看全部任务')
    await allBtn.trigger('click')
    expect(actions.emitted('all')).toEqual([[]])
    wrapper.unmount()
  })
  it.each(['forbidden', 'error'] as const)('%s不显示查看全部', readState => {
    const { wrapper } = render('job', false, readState)
    expect(wrapper.findComponent(components.VBtn).exists()).toBe(false)
    wrapper.unmount()
  })
  it('读取中不触发跳转', async () => {
    const { wrapper, actions } = render('job', true)
    await wrapper.get('[aria-label="查看全部任务"]').trigger('click')
    expect(actions.emitted('all')).toBeUndefined()
    wrapper.unmount()
  })
})
