import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import CvatConnectionActions from '../../../frontend/components/CvatConnectionActions.vue'

beforeAll(() => { vi.stubGlobal('visualViewport', undefined) })
afterAll(() => { vi.unstubAllGlobals() })

async function render(canWrite: boolean, canAdmin: boolean, enabled = true, testBusy = false) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { render: () => null } },
    { path: '/imports/new', component: { render: () => null } }] })
  await router.push('/')
  await router.isReady()
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(CvatConnectionActions, {
    name: '研发数据源', connectionId: '94802e79-a693-4351-9603-b4a8975eaca1', enabled,
    canWrite, canAdmin, testing: testBusy, testBusy, importHref: '/imports/new',
  }) }) }), { global: { plugins: [router, createVuetify({ components, defaults: { VMenu: { attach: true, transition: false } } })] } })
  await flushPromises()
  return { wrapper, router, actions: wrapper.getComponent(CvatConnectionActions) }
}

describe('CVAT真实Vuetify更多菜单', () => {
  it('管理员默认仅三个图标，更多展开才显示次要动作', async () => {
    const ctx = await render(true, true)
    expect(ctx.wrapper.findAll('.cvat-connection-actions button')).toHaveLength(3)
    expect(ctx.wrapper.find('.v-list-item').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('.v-list-item').map(item => item.text())).toEqual(['测试连接', '从此连接导入数据', '轮换 Token'])
    await ctx.wrapper.findAll('.v-list-item').find(item => item.text() === '测试连接')!.trigger('click')
    expect(ctx.actions.emitted('test')).toHaveLength(1)
    ctx.wrapper.unmount()
  })

  it('只读成员只有详情图标，无更多和删除', async () => {
    const ctx = await render(false, false)
    expect(ctx.wrapper.findAll('.cvat-connection-actions button')).toHaveLength(1)
    expect(ctx.wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    expect(ctx.wrapper.find('[aria-label^="删除连接"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(ctx.actions.emitted('details')).toHaveLength(1)
    ctx.wrapper.unmount()
  })

  it('写权限不开放轮换或删除，导入使用原导航', async () => {
    const ctx = await render(true, false)
    expect(ctx.wrapper.find('[aria-label^="删除连接"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    expect(ctx.wrapper.findAll('.v-list-item')).toHaveLength(2)
    const navigation = new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => { remove(); reject(new Error('Import navigation did not complete')) }, 1000)
      const remove = ctx.router.afterEach(() => { clearTimeout(timer); remove(); resolve() })
    })
    await ctx.wrapper.get('a.v-list-item').trigger('click')
    await navigation
    expect(ctx.router.currentRoute.value.path).toBe('/imports/new')
    ctx.wrapper.unmount()
  })

  it('停用连接的测试和导入禁用，删除仍走原事件', async () => {
    const ctx = await render(true, true, false)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    const items = ctx.wrapper.findAll('.v-list-item')
    expect(items[0].classes()).toContain('v-list-item--disabled')
    expect(items[1].classes()).toContain('v-list-item--disabled')
    await ctx.wrapper.get('[aria-label="删除连接 研发数据源"]').trigger('click')
    expect(ctx.actions.emitted('delete')).toHaveLength(1)
    ctx.wrapper.unmount()
  })

  it('测试在途只禁用测试项，保留其他原有动作', async () => {
    const ctx = await render(true, true, true, true)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    const items = ctx.wrapper.findAll('.v-list-item')
    expect(items[0].classes()).toContain('v-list-item--disabled')
    expect(items[1].classes()).not.toContain('v-list-item--disabled')
    expect(items[2].classes()).not.toContain('v-list-item--disabled')
    ctx.wrapper.unmount()
  })
})
