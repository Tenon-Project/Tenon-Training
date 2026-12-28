import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetConfigsPanel from '@plugin/components/DatasetConfigsPanel.vue'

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
  const confirm = vi.fn(async () => false)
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
      provide: { httpClient: { get, post }, pluginFrontendHost: { notify: vi.fn(), confirm } },
    },
  })
  await flushPromises()
  return { wrapper, get, post, confirm, panel: wrapper.getComponent(DatasetConfigsPanel) }
}

describe('数据集配置与切分面板', () => {
  it('空态给出配置用途说明而不是纯占位', async () => {
    const ctx = await render([])
    expect(ctx.wrapper.find('.configs-panel__header').exists()).toBe(true)
    expect(ctx.wrapper.find('.configs-panel__body').exists()).toBe(true)
    expect(ctx.wrapper.get('.configs-panel__empty img').attributes('src')).toMatch(/\/no-data-profile\.svg$/)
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
      expect.objectContaining({ suppressErrorToast: true }),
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

  it('同名切分提交前弹出覆盖确认：取消不发请求，确认后提交', async () => {
    const ctx = await render([
      {
        id: CONFIG_ID,
        name: 'default',
        default_split: 'train',
        created_at: null,
        splits: [
          { id: 'split-1', name: 'train', version_ref: VERSION_ID, file_patterns: ['train/'], sample_count: 3 },
        ],
      },
    ])
    const addSplit = ctx.wrapper.findAll('button').find(button => button.text().includes('新增切分'))
    expect(addSplit).toBeTruthy()
    await addSplit!.trigger('click')
    await flushPromises()
    const nameInput = ctx.wrapper.findAll('input').find(input => !input.attributes('readonly') && input.element.value === '')
    expect(nameInput).toBeTruthy()
    await nameInput!.setValue('train')
    const saveButtons = ctx.wrapper.findAll('button').filter(button => button.text().includes('保存'))
    expect(saveButtons.length).toBeGreaterThan(0)
    const save = saveButtons[saveButtons.length - 1]
    // confirm 默认 false：提交必须先走覆盖确认且不发请求
    await save.trigger('click')
    await flushPromises()
    expect(ctx.confirm).toHaveBeenCalledTimes(1)
    expect(ctx.post).not.toHaveBeenCalled()
    // 确认后继续提交（upsert 覆盖语义）
    ctx.confirm.mockResolvedValue(true)
    await save.trigger('click')
    await flushPromises()
    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/datasets/${DATASET_ID}/configs/${CONFIG_ID}/splits/create`),
      expect.objectContaining({ name: 'train' }),
      expect.objectContaining({ suppressErrorToast: true }),
    )
    ctx.wrapper.unmount()
  })

  it('覆盖确认期间修改配置名称后不提交未经确认的内容', async () => {
    const ctx = await render([
      { id: CONFIG_ID, name: 'default', default_split: 'train', created_at: null, splits: [] },
    ])
    let approve!: (value: boolean) => void
    ctx.confirm.mockImplementationOnce(() => new Promise<boolean>(resolve => { approve = resolve }))
    await ctx.wrapper.findAll('button').find(button => button.text().includes('新建配置'))!.trigger('click')
    await flushPromises()
    const name = ctx.wrapper.findAll('input')[0]
    await name.setValue('default')
    await ctx.wrapper.findAll('button').find(button => button.text().includes('保存'))!.trigger('click')
    await flushPromises()
    await name.setValue('other')
    approve(true)
    await flushPromises()
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('同名配置提交前弹出覆盖确认，确认后按 upsert 提交', async () => {
    const ctx = await render([
      { id: CONFIG_ID, name: 'default', default_split: 'train', created_at: null, splits: [] },
    ])
    const createButton = ctx.wrapper.findAll('button').find(button => button.text().includes('新建配置'))
    expect(createButton).toBeTruthy()
    await createButton!.trigger('click')
    await flushPromises()
    const inputs = ctx.wrapper.findAll('input')
    await inputs[0].setValue('default')
    const saveButtons = ctx.wrapper.findAll('button').filter(button => button.text().includes('保存'))
    const save = saveButtons[saveButtons.length - 1]
    await save.trigger('click')
    await flushPromises()
    expect(ctx.confirm).toHaveBeenCalledTimes(1)
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.confirm.mockResolvedValue(true)
    await save.trigger('click')
    await flushPromises()
    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/datasets/${DATASET_ID}/configs/create`),
      expect.objectContaining({ name: 'default' }),
      expect.objectContaining({ suppressErrorToast: true }),
    )
    ctx.wrapper.unmount()
  })
})
