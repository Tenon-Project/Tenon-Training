import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetRowActions from '../../../frontend/components/DatasetRowActions.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())
async function render(canWrite = false, canGovern = false, busy = false) {
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(DatasetRowActions, { canWrite, canGovern, busy }) }) }), {
    global: { plugins: [createVuetify({ components, defaults: { VMenu: { attach: true, transition: false } } })] },
  })
  await flushPromises()
  return { wrapper, actions: wrapper.getComponent(DatasetRowActions) }
}
describe('数据集常用图标与更多菜单', () => {
  it('只读入口只有详情与更多，菜单保留浏览/比较/复制', async () => {
    const ctx = await render()
    expect(ctx.wrapper.findAll('.sm-row-actions button')).toHaveLength(2)
    expect(ctx.wrapper.find('[aria-label="删除"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('[role="menuitem"]').map(item => item.text())).toEqual(['浏览文件', '版本对比', '复制最新版本 ID'])
    await ctx.wrapper.findAll('[role="menuitem"]').find(item => item.text() === '浏览文件')!.trigger('click')
    expect(ctx.actions.emitted('browse')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('写与治理权限独立，常用删除只发确认事件', async () => {
    const ctx = await render(true, true)
    expect(ctx.wrapper.findAll('.sm-row-actions button')).toHaveLength(3)
    await ctx.wrapper.get('[aria-label="删除"]').trigger('click')
    expect(ctx.actions.emitted('delete')).toHaveLength(1)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('[role="menuitem"]').map(item => item.text())).toEqual(['浏览文件', '版本对比', '数据治理', '上传新版本', '复制最新版本 ID'])
    ctx.wrapper.unmount()
  })
  it('治理读权限不授予上传或删除', async () => {
    const ctx = await render(false, true)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.text()).toContain('数据治理')
    expect(ctx.wrapper.text()).not.toContain('上传新版本')
    expect(ctx.wrapper.find('[aria-label="删除"]').exists()).toBe(false)
    ctx.wrapper.unmount()
  })
  it('删除在途禁用而详情仍可用', async () => {
    const ctx = await render(true, false, true)
    expect(ctx.wrapper.get('[aria-label="删除"]').attributes('disabled')).toBeDefined()
    await ctx.wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(ctx.actions.emitted('details')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
})
