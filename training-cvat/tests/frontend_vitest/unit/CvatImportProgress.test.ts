import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import CvatImportProgress from '../../../frontend/components/CvatImportProgress.vue'

const items = [
  { title: '验证连接', description: '选择当前项目的 CVAT 连接', summary: '研发 CVAT' },
  { title: '选择数据', description: '选择整个 Project 或单个 Task', summary: '道路缺陷' },
  { title: '训练模板', description: '选择数据布局和训练入口', summary: '' },
  { title: '确认导入', description: '命名不可变数据集快照', summary: '' },
]

describe('CvatImportProgress', () => {
  it('renders the localized current-step summary and the real completion state', () => {
    const wrapper = mount(CvatImportProgress, {
      props: { currentStep: 3, items },
      global: {
        stubs: { VIcon: { template: '<i aria-hidden="true" />' } },
      },
    })

    const steps = wrapper.findAll('.cvat-progress-item')

    expect(wrapper.text()).toContain('第 3 步，共 4 步')
    expect(steps).toHaveLength(4)
    expect(steps[0].classes()).toContain('cvat-progress-item--complete')
    expect(steps[1].classes()).toContain('cvat-progress-item--complete')
    expect(steps[2].classes()).toContain('cvat-progress-item--active')
    expect(steps[2].attributes('aria-current')).toBe('step')
    expect(steps[3].classes()).not.toContain('cvat-progress-item--complete')
  })
})
