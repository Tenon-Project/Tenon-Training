import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import EnvPresetVersionActions from '../../../frontend/components/EnvPresetVersionActions.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())
async function render(
  canWrite = false, canDelete = false, canBuild = false,
  buildDisabled = false, busy = false, canViewLog = false,
) {
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(EnvPresetVersionActions, { canWrite, canDelete, canBuild, buildDisabled, busy, canViewLog }) }) }), {
    global: { plugins: [createVuetify({ components, defaults: { VMenu: { attach: true, transition: false } } })] },
  })
  await flushPromises()
  return { wrapper, actions: wrapper.getComponent(EnvPresetVersionActions) }
}
describe('版本详情直接操作与更多', () => {
  it('只读不显示操作和空更多', async () => {
    const ctx = await render()
    expect(ctx.wrapper.find('.sm-row-actions').exists()).toBe(false)
    ctx.wrapper.unmount()
  })
  it('Docker写权限的更多只有复制，不能创建构建能力', async () => {
    const ctx = await render(true)
    await ctx.wrapper.get('[aria-label="更多版本操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('[role="menuitem"]').map(item => item.text())).toEqual(['复制此版本'])
    await ctx.wrapper.get('[role="menuitem"]').trigger('click')
    expect(ctx.actions.emitted('copy')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('删除权限独立，删除只发确认事件', async () => {
    const ctx = await render(false, true)
    expect(ctx.wrapper.find('[aria-label="更多版本操作"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="删除版本"]').trigger('click')
    expect(ctx.actions.emitted('delete')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('远端构建在途保留禁用项，复制仍可用', async () => {
    const ctx = await render(true, false, true, true)
    await ctx.wrapper.get('[aria-label="更多版本操作"]').trigger('click')
    await flushPromises()
    const items = ctx.wrapper.findAll('[role="menuitem"]')
    expect(items.map(item => item.text())).toEqual(['复制此版本', '构建 wheel 缓存'])
    expect(items[1].attributes('aria-disabled')).toBe('true')
    expect(items[0].attributes('aria-disabled')).not.toBe('true')
    await items[1].trigger('click')
    expect(ctx.actions.emitted('build')).toBeUndefined()
    ctx.wrapper.unmount()
  })
  it('本地写入在途禁用全部控制', async () => {
    const ctx = await render(true, true, true, false, true)
    for (const button of ctx.wrapper.findAll('.sm-row-actions button')) expect(button.attributes('disabled')).toBeDefined()
    ctx.wrapper.unmount()
  })
  it('只读用户已有构建记录时仍可打开构建日志', async () => {
    const ctx = await render(false, false, false, false, false, true)
    expect(ctx.wrapper.find('.sm-row-actions').exists()).toBe(true)
    expect(ctx.wrapper.find('[aria-label="删除版本"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="更多版本操作"]').trigger('click')
    await flushPromises()
    const items = ctx.wrapper.findAll('[role="menuitem"]')
    const labels = items.map(item => item.text())
    expect(labels).toContain('构建日志')
    // 只读用户没有构建能力，菜单里不应出现「构建 wheel 缓存」。
    expect(labels).not.toContain('构建 wheel 缓存')
    await items[labels.indexOf('构建日志')].trigger('click')
    expect(ctx.actions.emitted('viewLog')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('无构建记录时不提供构建日志入口', async () => {
    const ctx = await render(true, false, true, false, false, false)
    await ctx.wrapper.get('[aria-label="更多版本操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('[role="menuitem"]').map(item => item.text())).toEqual(['复制此版本', '构建 wheel 缓存'])
    ctx.wrapper.unmount()
  })
})
