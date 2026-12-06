import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import PipelineRowActions from '../../../frontend/components/PipelineRowActions.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

async function render(props: { canWrite: boolean; canRun: boolean; busy: boolean; readyToRun: boolean }) {
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, { default: () => h(PipelineRowActions, props) }),
  }), {
    global: {
      plugins: [createVuetify({ components, defaults: { VMenu: { attach: true, transition: false } } })],
      provide: { pluginSDK: { i18n: (key: string) => ({
        'training_core.pipelines.detail': zhCN.training_core.pipelines.detail,
        'training_core.pipelines.delete': zhCN.training_core.pipelines.delete,
        'training_core.pipelines.run': zhCN.training_core.pipelines.run,
        'training_core.pipelines.actions.more': zhCN.training_core.pipelines.actions.more,
      }[key] || key) } },
    },
  })
  await flushPromises()
  return { wrapper, actions: wrapper.getComponent(PipelineRowActions) }
}

describe('流水线行与卡片操作', () => {
  it('只读无运行权限时只保留详情，不渲染空的删除或更多菜单', async () => {
    const ctx = await render({ canWrite: false, canRun: false, busy: false, readyToRun: false })

    expect(ctx.wrapper.findAll('.sm-row-actions > button')).toHaveLength(1)
    expect(ctx.wrapper.find('[aria-label="删除"]').exists()).toBe(false)
    expect(ctx.wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    await ctx.wrapper.get('[aria-label="详情"]').trigger('click')
    expect(ctx.actions.emitted('details')).toHaveLength(1)

    ctx.wrapper.unmount()
  })

  it('把执行放入更多，并对未就绪流水线保持禁用', async () => {
    const ctx = await render({ canWrite: false, canRun: true, busy: false, readyToRun: false })

    expect(ctx.wrapper.findAll('.sm-row-actions > button')).toHaveLength(2)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    const runItem = ctx.wrapper.get('[role="menuitem"]')
    expect(runItem.text()).toBe('执行')
    await runItem.trigger('click')
    expect(ctx.actions.emitted('run')).toBeUndefined()

    ctx.wrapper.unmount()
  })

  it('管理员常用查看和删除直显，更多菜单执行仍走原运行事件', async () => {
    const ctx = await render({ canWrite: true, canRun: true, busy: false, readyToRun: true })

    expect(ctx.wrapper.findAll('.sm-row-actions > button')).toHaveLength(3)
    await ctx.wrapper.get('[aria-label="详情"]').trigger('click')
    await ctx.wrapper.get('[aria-label="删除"]').trigger('click')
    expect(ctx.actions.emitted('details')).toHaveLength(1)
    expect(ctx.actions.emitted('delete')).toHaveLength(1)

    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    await ctx.wrapper.get('[role="menuitem"]').trigger('click')
    expect(ctx.actions.emitted('run')).toHaveLength(1)

    ctx.wrapper.unmount()
  })

  it('运行忙碌时禁用删除与执行，详情仍可用', async () => {
    const ctx = await render({ canWrite: true, canRun: true, busy: true, readyToRun: true })

    expect(ctx.wrapper.get('[aria-label="删除"]').attributes('disabled')).toBeDefined()
    await ctx.wrapper.get('[aria-label="详情"]').trigger('click')
    expect(ctx.actions.emitted('details')).toHaveLength(1)
    await ctx.wrapper.get('[aria-label="更多操作"]').trigger('click')
    await flushPromises()
    await ctx.wrapper.get('[role="menuitem"]').trigger('click')
    expect(ctx.actions.emitted('run')).toBeUndefined()

    ctx.wrapper.unmount()
  })
})
