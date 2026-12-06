import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import EnvPresetRowActions from '../../../frontend/components/EnvPresetRowActions.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())
async function render(canWrite = false, canDelete = false, busy = false) {
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(EnvPresetRowActions, { canWrite, canDelete, busy }) }) }), {
    global: { plugins: [createVuetify({ components, defaults: { VMenu: { attach: true, transition: false } } })] },
  })
  await flushPromises()
  return { wrapper, actions: wrapper.getComponent(EnvPresetRowActions) }
}
describe('环境预设常用操作', () => {
  it('只读仅显示详情，无空更多', async () => {
    const ctx = await render()
    expect(ctx.wrapper.findAll('.sm-row-actions button')).toHaveLength(1)
    await ctx.wrapper.get('[aria-label="展开详情"]').trigger('click')
    expect(ctx.actions.emitted('details')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('写权限与删除权限独立，更多只有已有新版本', async () => {
    const ctx = await render(true, false)
    expect(ctx.wrapper.find('[aria-label="删除"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="更多预设操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('[role="menuitem"]').map(item => item.text())).toEqual(['新版本'])
    await ctx.wrapper.get('[role="menuitem"]').trigger('click')
    expect(ctx.actions.emitted('newVersion')).toHaveLength(1)
    ctx.wrapper.unmount()
    const admin = await render(false, true)
    expect(admin.wrapper.find('[aria-label="更多预设操作"]').exists()).toBe(false)
    await admin.wrapper.get('[aria-label="删除"]').trigger('click')
    expect(admin.actions.emitted('delete')).toHaveLength(1)
    admin.wrapper.unmount()
  })
  it('在途禁用全部入口', async () => {
    const ctx = await render(true, true, true)
    expect(ctx.wrapper.findAll('.sm-row-actions button')).toHaveLength(3)
    for (const button of ctx.wrapper.findAll('.sm-row-actions button')) expect(button.attributes('disabled')).toBeDefined()
    ctx.wrapper.unmount()
  })
})
