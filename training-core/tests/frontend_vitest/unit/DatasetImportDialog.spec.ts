import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetImportDialog from '../../../frontend/components/DatasetImportDialog.vue'

const PROJECT_ID = 'project-1'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

async function render(post = vi.fn(async () => ({ status: 1, data: { dataset_id: 'dataset-1', total_files: 3 } }))) {
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(DatasetImportDialog, {
        modelValue: true,
        projectId: PROJECT_ID,
        'onUpdate:modelValue': () => undefined,
      }),
    }),
  }), {
    global: {
      plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
      provide: { httpClient: { get: vi.fn(), post }, pluginFrontendHost: { notify: vi.fn() } },
    },
  })
  await flushPromises()
  return { wrapper, post, dialog: wrapper.getComponent(DatasetImportDialog) }
}

describe('外部数据集导入对话框', () => {
  it('默认使用 HuggingFace 并给出对应仓库填写示例', async () => {
    const ctx = await render()
    expect(ctx.wrapper.text()).toContain('从外部导入数据集')
    const placeholders = ctx.wrapper.findAll('input').map(input => String(input.attributes('placeholder') || ''))
    expect(placeholders.some(value => value.includes('squad'))).toBe(true)
    // 底部说明段已移除；改为校验两个来源按钮与分支/提交字段都就位。
    expect(ctx.wrapper.text()).toContain('分支 / 标签')
    expect(ctx.wrapper.text()).toContain('提交（可选）')
    ctx.wrapper.unmount()
  })

  it('切换到 ModelScope 后提示与示例随之变化', async () => {
    const ctx = await render()
    const modelScopeButton = ctx.wrapper.findAll('button').find(button => button.text().includes('ModelScope'))
    expect(modelScopeButton).toBeTruthy()
    await modelScopeButton!.trigger('click')
    await flushPromises()
    const placeholders = ctx.wrapper.findAll('input').map(input => String(input.attributes('placeholder') || ''))
    expect(placeholders.some(value => value.includes('modelscope/clue'))).toBe(true)
    expect(ctx.wrapper.text()).toContain('组织/名称')
    ctx.wrapper.unmount()
  })

  it('提交时发送导入所需字段并在成功后触发事件', async () => {
    const ctx = await render()
    const repoInput = ctx.wrapper.findAll('input').find(input =>
      String(input.attributes('placeholder') || '').includes('squad'))
    expect(repoInput).toBeTruthy()
    await repoInput!.setValue('stanfordnlp/imdb')
    await flushPromises()
    const submitButton = ctx.wrapper.findAll('button').find(button => button.text().includes('开始导入'))
    expect(submitButton).toBeTruthy()
    await submitButton!.trigger('click')
    await flushPromises()

    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/projects/${PROJECT_ID}/dataset-imports/create`),
      expect.objectContaining({
        provider: 'hf',
        repo_id: 'stanfordnlp/imdb',
        // 分支/提交都留空时发空串，由后端按 provider 默认分支归一
        //（HF=main、ModelScope=master）；前端不得替 provider 预设分支名。
        revision: '',
        dataset_name: 'imdb',
      }),
      expect.objectContaining({ suppressErrorToast: true }),
    )
    expect(ctx.dialog.emitted('imported')).toHaveLength(1)
    ctx.wrapper.unmount()
  })

  it('分支有值时提交按该分支发送 revision', async () => {
    const ctx = await render()
    const repoInput = ctx.wrapper.findAll('input').find(input =>
      String(input.attributes('placeholder') || '').includes('squad'))
    expect(repoInput).toBeTruthy()
    await repoInput!.setValue('stanfordnlp/imdb')
    await flushPromises()
    // 手输分支经 Vuetify 失焦提交后写入 model；单测经 v-model 通道驱动同一
    // 契约（DOM 焦点链由真实浏览器 E2E 覆盖），验证提交时 revision 跟随分支。
    const branchCombo = ctx.wrapper.findAllComponents({ name: 'VAutocomplete' })[0]
    branchCombo.vm.$emit('update:modelValue', 'dev')
    await flushPromises()
    const submitButton = ctx.wrapper.findAll('button').find(button => button.text().includes('开始导入'))
    expect(submitButton).toBeTruthy()
    await submitButton!.trigger('click')
    await flushPromises()

    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/projects/${PROJECT_ID}/dataset-imports/create`),
      expect.objectContaining({
        provider: 'hf',
        repo_id: 'stanfordnlp/imdb',
        revision: 'dev',
      }),
      expect.objectContaining({ suppressErrorToast: true }),
    )
    ctx.wrapper.unmount()
  })

  it('仓库标识非法时不发起请求并给出字段级错误', async () => {
    const ctx = await render()
    const repoInput = ctx.wrapper.findAll('input').find(input =>
      String(input.attributes('placeholder') || '').includes('squad'))
    await repoInput!.setValue('bad repo!!')
    await flushPromises()
    const submitButton = ctx.wrapper.findAll('button').find(button => button.text().includes('开始导入'))
    await submitButton!.trigger('click')
    await flushPromises()

    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.wrapper.text()).toContain('仓库标识只能包含')
    ctx.wrapper.unmount()
  })

  it('导入失败时展示业务错误文案且不关闭对话框', async () => {
    // 模拟 axios 结构错误：裸 message 是传输层文案，对话框必须展示响应体业务 message。
    const axiosLikeError = new Error('Request failed with status code 404')
    axiosLikeError.response = {
      data: { status: 0, code: 'training.not_found', message: 'ModelScope 数据集或修订不存在' },
    }
    const ctx = await render(vi.fn(async () => {
      throw axiosLikeError
    }))
    const repoInput = ctx.wrapper.findAll('input').find(input =>
      String(input.attributes('placeholder') || '').includes('squad'))
    await repoInput!.setValue('squad')
    await flushPromises()
    const submitButton = ctx.wrapper.findAll('button').find(button => button.text().includes('开始导入'))
    await submitButton!.trigger('click')
    await flushPromises()

    expect(ctx.dialog.emitted('imported')).toBeUndefined()
    expect(ctx.wrapper.text()).toContain('ModelScope 数据集或修订不存在')
    expect(ctx.wrapper.text()).not.toContain('Request failed with status code')
    ctx.wrapper.unmount()
  })

  it('两个来源切换按钮都渲染品牌图标', async () => {
    const ctx = await render()
    // 两者都用官方资源：HuggingFace 内联 SVG，ModelScope 内联 PNG。
    expect(ctx.wrapper.findAll('svg').length).toBeGreaterThan(0)
    const marks = ctx.wrapper.findAll('img.provider-logo__image')
    expect(marks.length).toBeGreaterThan(0)
    expect(String(marks[0].attributes('src') || '')).toMatch(/^data:image\/png;base64,/)
    ctx.wrapper.unmount()
  })
})
