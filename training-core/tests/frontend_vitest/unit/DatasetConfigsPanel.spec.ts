import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetConfigsPanel from '../../../frontend/components/DatasetConfigsPanel.vue'

const DATASET_ID = 'dataset-1'
const CONFIG_ID = 'config-1'
const VERSION_ID = 'version-1'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function vuetify() {
  return createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })
}

async function render(configs: unknown[], post = vi.fn(async () => ({ status: 1, data: {} }))) {
  const get = vi.fn(async (url: string) => {
    if (url.endsWith('/configs')) return { status: 1, data: { list: configs } }
    return { status: 1, data: {} }
  })
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(DatasetConfigsPanel, {
        datasetId: DATASET_ID,
        canWrite: true,
        versions: [{ id: VERSION_ID, version: 'v1' }],
      }),
    }),
  }), {
    global: {
      plugins: [vuetify()],
      provide: { httpClient: { get, post }, pluginFrontendHost: { notify: vi.fn() } },
    },
  })
  await flushPromises()
  return { wrapper, get, post, panel: wrapper.getComponent(DatasetConfigsPanel) }
}

describe('数据集配置与切分面板', () => {
  it('空态给出配置用途说明而不是纯占位', async () => {
    const ctx = await render([])
    expect(ctx.wrapper.find('.configs-panel__header').exists()).toBe(true)
    expect(ctx.wrapper.find('.configs-panel__body').exists()).toBe(true)
    expect(ctx.wrapper.find('.configs-panel__empty-icon').exists()).toBe(true)
    expect(ctx.wrapper.text()).toContain('还没有配置')
    expect(ctx.wrapper.text()).toContain('train / validation / test')
    ctx.wrapper.unmount()
  })

  it('渲染配置及其切分摘要', async () => {
    const ctx = await render([
      {
        id: CONFIG_ID,
        name: 'default',
        default_split: 'train',
        created_at: '2026-01-02T00:00:00+00:00',
        splits: [
          {
            id: 'split-1',
            name: 'train',
            version_ref: VERSION_ID,
            file_patterns: ['train/', 'data/*.jsonl'],
            sample_count: 1200,
          },
        ],
      },
    ])
    const text = ctx.wrapper.text()
    expect(text).toContain('default')
    expect(text).toContain('默认 train')
    expect(text).toContain('train/')
    expect(text).toContain('1200 条样本')
    ctx.wrapper.unmount()
  })

  it('创建配置提交名称与默认切分', async () => {
    const ctx = await render([])
    await ctx.panel.vm.$nextTick()
    const buttons = ctx.wrapper.findAll('button')
    const createButton = buttons.find(button => button.text().includes('新建配置'))
    expect(createButton).toBeTruthy()
    await createButton!.trigger('click')
    await flushPromises()

    const inputs = ctx.wrapper.findAll('input')
    expect(inputs.length).toBeGreaterThan(0)
    await inputs[0].setValue('default')
    const saveButtons = ctx.wrapper.findAll('button').filter(button => button.text().includes('保存'))
    expect(saveButtons.length).toBeGreaterThan(0)
    await saveButtons[saveButtons.length - 1].trigger('click')
    await flushPromises()

    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/datasets/${DATASET_ID}/configs/create`),
      expect.objectContaining({ name: 'default' }),
    )
    ctx.wrapper.unmount()
  })

  it('加载失败时展示错误与重试入口', async () => {
    const get = vi.fn(async () => {
      throw new Error('配置服务不可用')
    })
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(DatasetConfigsPanel, {
          datasetId: DATASET_ID,
          canWrite: false,
          versions: [],
        }),
      }),
    }), {
      global: {
        plugins: [vuetify()],
        provide: { httpClient: { get, post: vi.fn() }, pluginFrontendHost: { notify: vi.fn() } },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('配置加载失败')
    wrapper.unmount()
  })
})
