import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetImportDialog from '@plugin/components/DatasetImportDialog.vue'
import type { DatasetImportEditSeed } from '@plugin/utils/importComponents.ts'

const PROJECT_ID = 'project-1'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

interface RenderOptions {
  post?: ReturnType<typeof vi.fn>
  host?: Record<string, unknown>
  editSeed?: DatasetImportEditSeed
}

async function render(options: RenderOptions | ReturnType<typeof vi.fn> = {}) {
  const post = typeof options === 'function'
    ? options
    : (options.post ?? vi.fn(async () => ({ status: 1, data: { dataset_id: 'dataset-1', total_files: 3 } })))
  const hostExtra = typeof options === 'function' ? {} : (options.host ?? {})
  const updates: boolean[] = []
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(DatasetImportDialog, {
        modelValue: true,
        projectId: PROJECT_ID,
        editSeed: typeof options === 'function' ? undefined : options.editSeed,
        'onUpdate:modelValue': (value: boolean) => { updates.push(value) },
      }),
    }),
  }), {
    global: {
      plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
      provide: { httpClient: { get: vi.fn(), post }, pluginFrontendHost: { notify: vi.fn(), ...hostExtra } },
    },
  })
  await flushPromises()
  return { wrapper, post, updates, dialog: wrapper.getComponent(DatasetImportDialog) }
}

/** 构造宿主提供的插件外部导入来源元数据与加载桩。 */
function externalSourceHost() {
  const SourceStub = defineComponent({
    name: 'ExternalImportSourceStub',
    props: { projectId: { type: String, default: '' }, embedded: { type: Boolean, default: false } },
    emits: ['submitted'],
    template: '<div data-testid="external-import-stub" :data-embedded="String(embedded)"><button type="button" data-testid="external-submit" @click="$emit(\'submitted\', { id: \'run-1\', dataset_name: \'demo\', requested_version: \'v1\', status: \'queued\' })">submit</button></div>',
  })
  const loadComponent = vi.fn(async () => SourceStub)
  const listComponents = vi.fn(async () => [
    {
      plugin_id: 'training-cvat',
      component_name: 'CvatImportWizard',
      entry_file: 'CvatImportWizard.vue',
      component_type: 'page',
      route_path: '/plugins/training-cvat/projects/:projectId/imports/new',
      required_permission: 'plugin.training-cvat.import.write',
      props: {
        external_import_provider: 'cvat',
        external_import_label: 'CVAT',
        external_import_icon: 'mdi-vector-polygon',
      },
    },
    {
      plugin_id: 'other-plugin',
      component_name: 'OtherPage',
      entry_file: 'OtherPage.vue',
      component_type: 'page',
    },
  ])
  return { listComponents, loadComponent }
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

  it('复用原表单修改 ModelScope：锁定来源并回显原提交、名称和版本', async () => {
    const commit = 'b'.repeat(40)
    const ctx = await render({ editSeed: {
      provider: 'modelscope', runId: 'job-1', parameters: { repo_id: 'org/demo', revision: commit, dataset_name: 'local-name', version_label: 'v2' },
    } })
    expect(ctx.wrapper.find('.v-btn-toggle').exists()).toBe(false)
    expect(ctx.wrapper.text()).toContain('修改导入参数')
    expect(ctx.wrapper.text()).toContain('组织/名称')
    const values = ctx.wrapper.findAll('input').map(input => (input.element as HTMLInputElement).value)
    expect(values).toContain('org/demo')
    expect(values).toContain('local-name')
    expect(values).toContain('v2')
    const submit = ctx.wrapper.findAll('button').find(button => button.text().includes('开始导入'))
    await submit!.trigger('click')
    await flushPromises()
    expect(ctx.post).toHaveBeenCalledWith(expect.stringContaining('/dataset-imports/job-1/modify'),
      { provider: 'modelscope', repo_id: 'org/demo', revision: commit, dataset_name: 'local-name', version_label: 'v2' },
      expect.objectContaining({ suppressErrorToast: true }))
    expect(ctx.dialog.emitted('imported')).toHaveLength(1)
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

  it.each(['hf', 'modelscope'])('插件不能覆盖内置来源 %s', async provider => {
    const host = externalSourceHost()
    const components = await host.listComponents()
    components[0]!.props!.external_import_provider = provider
    host.listComponents.mockResolvedValue(components)
    const ctx = await render({ host })
    expect(host.loadComponent).not.toHaveBeenCalled()
    expect(ctx.wrapper.text()).not.toContain('CVAT')
    ctx.wrapper.unmount()
  })

  it('插件声明 external_import_provider 时在来源切换中出现对应来源', async () => {
    const host = externalSourceHost()
    const ctx = await render({ host })
    expect(host.listComponents).toHaveBeenCalledWith('page')
    expect(host.loadComponent).toHaveBeenCalledWith('training-cvat', 'CvatImportWizard.vue', expect.objectContaining({
      plugin_id: 'training-cvat',
      component_name: 'CvatImportWizard',
    }))
    const externalButton = ctx.wrapper.findAll('button').find(button => button.text().trim() === 'CVAT')
    expect(externalButton).toBeTruthy()
    ctx.wrapper.unmount()
  })

  it('未提供外部导入来源组件时来源切换不出现额外来源', async () => {
    const ctx = await render()
    expect(ctx.wrapper.findAll('button').some(button => button.text().trim() === 'CVAT')).toBe(false)
    ctx.wrapper.unmount()
  })

  it('切换到外部来源后嵌入渲染对应组件并隐藏通用开始导入按钮', async () => {
    const host = externalSourceHost()
    const ctx = await render({ host })
    const externalButton = ctx.wrapper.findAll('button').find(button => button.text().trim() === 'CVAT')
    await externalButton!.trigger('click')
    await flushPromises()

    const stub = ctx.wrapper.get('[data-testid="external-import-stub"]')
    expect(stub.attributes('data-embedded')).toBe('true')
    const submit = ctx.wrapper.findAll('button').find(button => button.text().includes('开始导入'))
    expect(submit).toBeUndefined()
    ctx.wrapper.unmount()
  })

  it('外部来源导入提交后触发 imported 事件并关闭对话框', async () => {
    const host = externalSourceHost()
    const ctx = await render({ host })
    const externalButton = ctx.wrapper.findAll('button').find(button => button.text().trim() === 'CVAT')
    await externalButton!.trigger('click')
    await flushPromises()
    await ctx.wrapper.get('[data-testid="external-submit"]').trigger('click')
    await flushPromises()

    expect(ctx.dialog.emitted('imported')).toEqual([[
      expect.objectContaining({ provider: 'cvat', run_id: 'run-1', state: 'queued' }),
    ]])
    expect(ctx.updates).toContain(false)
    ctx.wrapper.unmount()
  })

  it('外部来源组件加载失败时不展示该来源', async () => {
    const host = {
      ...externalSourceHost(),
      loadComponent: vi.fn(async () => { throw new Error('load failed') }),
    }
    const ctx = await render({ host })
    await flushPromises()
    expect(ctx.wrapper.findAll('button').some(button => button.text().trim() === 'CVAT')).toBe(false)
    ctx.wrapper.unmount()
  })
})
