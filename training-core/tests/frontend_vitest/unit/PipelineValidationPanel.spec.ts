import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import PipelineValidationPanel from '../../../frontend/components/PipelineValidationPanel.vue'
import locale from '../../../frontend/i18n/zh-CN.json'

const copy = locale.training_core.pipelines.editor
function panel(props: Partial<{ errors: string[]; warnings: string[]; isValid: boolean; loading: boolean; canValidate: boolean }> = {}) {
  return mount(PipelineValidationPanel, {
    props: { errors: [], warnings: [], isValid: false, loading: false, canValidate: true, ...props },
    global: {
      provide: { pluginSDK: { i18n: (key: string) => key === 'training_core.common.empty' ? '—' : copy[key.split('.').at(-1) as keyof typeof copy] } },
      stubs: {
        VIcon: { props: ['icon', 'color'], template: '<i :data-icon="icon" :data-color="color" />' },
        VBtn: { props: ['loading'], emits: ['click'], template: '<button :disabled="loading" @click="$emit(\'click\')"><slot /></button>' },
      },
    },
  })
}

describe('pipeline validation feedback', () => {
  it('keeps unchecked results neutral and does not claim zero issues', () => {
    const wrapper = panel()
    expect(wrapper.get('[role="status"]').text()).toBe(copy.notChecked)
    expect(wrapper.findAll('.pipeline-validation-panel__summary-card--pending')).toHaveLength(2)
    expect(wrapper.findAll('strong').map(item => item.text())).toEqual(['—', '—'])
    expect(wrapper.find('[data-color="success"]').exists()).toBe(false)
  })

  it('hides stale errors and success while validation runs, and prevents repeat clicks', async () => {
    const wrapper = panel({ isValid: true, errors: ['旧错误'], warnings: ['旧警告'], loading: true })
    expect(wrapper.get('[role="status"]').text()).toBe(copy.validationInProgress)
    expect(wrapper.text()).not.toContain('旧错误')
    expect(wrapper.text()).not.toContain('旧警告')
    expect(wrapper.find('[data-color="success"]').exists()).toBe(false)
    await wrapper.get('button').trigger('click')
    expect(wrapper.emitted('validate')).toBeUndefined()
    await wrapper.setProps({ loading: false, errors: ['入口脚本缺失'], warnings: ['输入未配置'], isValid: false })
    expect(wrapper.text()).toContain('入口脚本缺失')
    expect(wrapper.text()).toContain('输入未配置')
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
    await wrapper.get('button').trigger('click')
    expect(wrapper.emitted('validate')).toHaveLength(1)
  })

  it('shows topology success only for a completed valid result', () => {
    const wrapper = panel({ isValid: true })
    expect(wrapper.get('.pipeline-validation-panel__success').text()).toBe(copy.noIssues)
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
  })

  it('keeps warnings visible and removes validation actions for read-only users', () => {
    const wrapper = panel({ isValid: true, warnings: ['输入未配置'], canValidate: false })
    expect(wrapper.text()).toContain('输入未配置')
    expect(wrapper.find('button').exists()).toBe(false)
  })
})
