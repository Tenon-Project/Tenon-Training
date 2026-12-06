import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { createVuetify } from 'vuetify'
import ProjectPanelPlaceholder from '../../frontend/components/ProjectPanelPlaceholder.vue'

describe('项目异步面板状态', () => {
  it('加载中保留可识别的占位区域', () => {
    const wrapper = mount(ProjectPanelPlaceholder, { global: { plugins: [createVuetify()] } })
    expect(wrapper.attributes('role')).toBe('status')
    expect(wrapper.attributes('aria-busy')).toBe('true')
    expect(wrapper.text()).toContain('加载中')
    wrapper.unmount()
  })

  it('模块失败只显示安全提示，不暴露内部异常', () => {
    const wrapper = mount(ProjectPanelPlaceholder, { props: { error: new Error('private-token=test-value') }, global: { plugins: [createVuetify()] } })
    expect(wrapper.attributes('role')).toBe('alert')
    expect(wrapper.attributes('aria-busy')).toBe('false')
    expect(wrapper.text()).toContain('项目加载失败')
    expect(wrapper.text()).not.toContain('private-token')
    wrapper.unmount()
  })
})
