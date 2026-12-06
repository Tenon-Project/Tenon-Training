import { mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import ExperimentJobRowActions from '../../../frontend/components/ExperimentJobRowActions.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function render(canArchive: boolean) {
  return mount(ExperimentJobRowActions, { props: { canArchive, busy: false }, global: { plugins: [createVuetify({ components })] } })
}
describe('实验任务常用与更多操作', () => {
  it('只读只有直接详情，无空更多', async () => {
    const wrapper = render(false)
    expect(wrapper.findAll('button')).toHaveLength(1)
    await wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(wrapper.emitted('details')).toHaveLength(1)
    wrapper.unmount()
  })
  it('归档在更多中，保留原确认事件', async () => {
    const wrapper = render(true)
    await wrapper.get('[aria-label="更多操作"]').trigger('click')
    const item = wrapper.findComponent(components.VListItem)
    expect(item.props('title')).toBe('从列表移除')
    item.vm.$emit('click')
    expect(wrapper.emitted('archive')).toHaveLength(1)
    wrapper.unmount()
  })
  it('菜单已经打开时busy仍不发归档事件', async () => {
    const wrapper = render(true)
    await wrapper.get('[aria-label="更多操作"]').trigger('click')
    await wrapper.setProps({ busy: true })
    wrapper.findComponent(components.VListItem).vm.$emit('click')
    expect(wrapper.emitted('archive')).toBeUndefined()
    wrapper.unmount()
  })
})
