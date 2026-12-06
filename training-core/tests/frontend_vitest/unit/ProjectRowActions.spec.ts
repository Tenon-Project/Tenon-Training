import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ProjectRowActions from '../../../frontend/components/ProjectRowActions.vue'

function render(canManage: boolean, busy = false) {
  return mount(ProjectRowActions, {
    props: { projectId: 'a932d74e-9376-4aba-8e59-7d6eccf14f89', canManage, busy },
    global: { stubs: { VBtn: { props: ['disabled'], emits: ['click'],
      template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot/></button>' } } },
  })
}
describe('项目常用图标操作', () => {
  it('观察者只有打开，不创建空更多或删除入口', async () => {
    const wrapper = render(false)
    expect(wrapper.findAll('button')).toHaveLength(1)
    expect(wrapper.find('[aria-label="删除项目"]').exists()).toBe(false)
    await wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(wrapper.emitted('open')).toHaveLength(1)
    wrapper.unmount()
  })
  it('可管理项目保留查看详情与删除，删除只发确认事件', async () => {
    const wrapper = render(true)
    expect(wrapper.findAll('button')).toHaveLength(2)
    await wrapper.get('[aria-label="删除项目"]').trigger('click')
    expect(wrapper.emitted('delete')).toHaveLength(1)
    wrapper.unmount()
  })
  it('删除在途不可重复触发，打开继续可用', async () => {
    const wrapper = render(true, true)
    expect(wrapper.get('[aria-label="删除项目"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[aria-label="删除项目"]').trigger('click')
    expect(wrapper.emitted('delete')).toBeUndefined()
    await wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(wrapper.emitted('open')).toHaveLength(1)
    wrapper.unmount()
  })
})
