import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import EnvPresetVersions from '@plugin/components/EnvPresetVersions.vue'
import { createRouter, createMemoryHistory } from 'vue-router'

const stubs = {
  VAlert: { template: '<aside><slot /></aside>' },
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VChip: { template: '<span><slot /></span>' },
  VIcon: { template: '<i><slot /></i>' },
  VList: { template: '<div><slot /></div>' },
  VListItem: {
    props: ['disabled', 'title'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled" @click="$emit(\'click\')">{{ title }}</button>',
  },
  VMenu: {
    template: '<div><slot name="activator" :props="{}" /><slot /></div>',
  },
  VProgressCircular: { template: '<div />' },
  // VDialog 真实实现会 teleport 到 body，桩化后便于断言弹窗是否打开。
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue" data-test="wheelhouse-log-dialog"><slot /></div>',
  },
  // 弹窗内部使用的容器类组件同样桩化，避免缺少 Vuetify defaults 注入。
  VCard: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<div><slot /></div>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardActions: { template: '<div><slot /></div>' },
  VDivider: { template: '<hr />' },
  VSpacer: { template: '<span />' },
  VProgressLinear: { template: '<div />' },
}

describe('版本深链分页恢复', () => {
  it('直接读取链接所在页，返回最新版本后重新读取第一页', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/presets', component: { template: '<div />' } }] })
    await router.push('/presets?presetId=preset-1&versionId=linked-version&versionPage=2'); await router.isReady()
    const row = (id: string, version: number) => ({ id, preset_id: 'preset-1', project_id: 'project-1', version, kind: 'docker', spec_json: {}, created_at: null })
    const get = vi.fn(async (_url: string, config: { params: { page: number } }) => ({ status: 1, data: {
      currentPage: config.params.page, maxPage: 2,
      list: config.params.page === 2 ? [row('linked-version', 1)] : Array.from({ length: 20 }, (_, index) => row(`first-${index}`, 21 - index)),
    } }))
    const wrapper = mount(EnvPresetVersions, { props: { preset: { id: 'preset-1', name: 'Runtime' }, projectId: 'project-1', canWrite: false, canDelete: false, refreshKey: 0, linkSelection: true },
      global: { plugins: [router], stubs, provide: { httpClient: { get }, pluginSDK: { i18n: (key: string) => key } } } })
    await flushPromises()
    expect(get.mock.calls[0]![1].params.page).toBe(2)
    expect(wrapper.text()).toContain('v1')
    const latest = wrapper.findAll('button').find(button => button.text().includes('training_core.envPresetVersions.actions.latest'))!
    await latest.trigger('click'); await flushPromises()
    expect(get.mock.calls.at(-1)![1].params.page).toBe(1)
    expect(router.currentRoute.value.query.versionId).toBeUndefined()
    wrapper.unmount()
  })
})

function getVersions() {
  return Promise.resolve({
    status: 1,
    data: {
      maxPage: 1,
      currentPage: 1,
      list: [
        {
          id: 'version-2',
          preset_id: 'preset-1',
          project_id: 'project-1',
          version: 2,
          kind: 'venv',
          spec_json: {
            python_version: '3.11',
            platform: 'linux',
            architecture: 'x86_64',
            cuda_version: '12.4',
            requirements_text: 'torch==2.4\ntransformers==4.44\n',
          },
          wheelhouse: { id: 'build-version-2', status: 'ready' },
          created_at: '2026-08-16T10:00:00Z',
        },
        {
          id: 'version-1',
          preset_id: 'preset-1',
          project_id: 'project-1',
          version: 1,
          kind: 'docker',
          spec_json: { docker_image: 'registry.example.test/pytorch:2.4', runtime: 'nvidia' },
          created_at: '2026-08-15T10:00:00Z',
        },
      ],
    },
  })
}

async function mountPanel(options: {
  canWrite?: boolean
  canDelete?: boolean
  get?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
  referencedJobCount?: number
} = {}) {
  const get = options.get ?? vi.fn(() => getVersions())
  const post = options.post ?? vi.fn().mockResolvedValue({ status: 1, data: { status: 'pending' } })
  const wrapper = mount(EnvPresetVersions, {
    props: {
      preset: { id: 'preset-1', name: 'PyTorch CUDA', archived: false },
      projectId: 'project-1',
      canWrite: options.canWrite ?? false,
      canDelete: options.canDelete ?? false,
      refreshKey: 0,
      referencedJobCount: options.referencedJobCount ?? 0,
    },
    global: {
      provide: {
        httpClient: { get, post },
        pluginSDK: { i18n: (key: string) => key },
        pluginFrontendHost: { notify: vi.fn(), confirm: vi.fn().mockResolvedValue(false) },
      },
      stubs,
    },
  })
  await flushPromises()
  return { get, post, wrapper }
}

function buttonWithText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((candidate) => candidate.text().includes(text))
  if (!button) throw new Error(`未找到按钮：${text}`)
  return button
}

describe('EnvPresetVersions', () => {
  it('keeps Docker runtime facts and shows its image reference once', async () => {
    const image = 'registry.example.invalid/team/pytorch:2.4'
    const { wrapper } = await mountPanel({ get: vi.fn().mockResolvedValue({ list: [{
      id: 'docker-v1', preset_id: 'preset-1', project_id: 'project-1', version: 1,
      kind: 'docker', created_at: '2026-10-16T04:00:00Z',
      spec_json: { framework: 'other', runtime: 'docker', docker_image: image, image_digest: 'sha256:abcdef', image_source_type: 'manual' },
    }], currentPage: 1, maxPage: 1 }) })
    expect(wrapper.get('.env-preset-versions__facts').text()).toContain('其他')
    expect(wrapper.get('.env-preset-versions__facts').text()).toContain('docker')
    expect(wrapper.get('.env-preset-versions__image-block').text()).toContain(image)
    expect(wrapper.get('.env-preset-versions__image-block').text()).toContain('sha256:abcdef')
    expect(wrapper.text().split(image)).toHaveLength(2)
    wrapper.unmount()
  })

  it('projects only real version fields without exposing internal identifiers to a read-only member', async () => {
    const { get, wrapper } = await mountPanel()

    expect(get).toHaveBeenCalledWith('/api/plugins/training-core/projects/project-1/env-presets/preset-1/versions', expect.objectContaining({ params: { page: 1, pageSize: 20 }, signal: expect.any(AbortSignal) }))
    expect(wrapper.text()).not.toContain('环境预设版本不可编辑')
    expect(wrapper.text()).toContain('Python 版本')
    expect(wrapper.text()).toContain('3.11')
    expect(wrapper.text()).not.toContain('已配置 2 条 requirements.txt 依赖')
    expect(wrapper.get('.env-preset-versions__facts').text()).toContain('2026')
    expect(wrapper.get('.env-preset-versions__version-nav').text()).toContain('2026')
    const requirementsList = wrapper.find('[data-test="env-preset-requirements-list"]')
    expect(requirementsList.exists()).toBe(true)
    expect(requirementsList.findAll('li').map(item => item.text())).toEqual([
      'torch==2.4', 'transformers==4.44',
    ])
    expect(wrapper.text()).not.toContain('version-2')
    expect(wrapper.text()).not.toContain('删除版本')
  })

  it('does not show redundant referenced-version banners', async () => {
    const { wrapper } = await mountPanel({ referencedJobCount: 5 })
    expect(wrapper.find('[data-test="env-preset-referenced-warning"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('已被 5 个训练任务引用')
    expect(wrapper.text()).not.toContain('版本不可编辑')
  })

  it('does not mistake the preset reference total for selected-version usage', async () => {
    const { wrapper } = await mountPanel({ canDelete: true, referencedJobCount: 5 })

    const action = wrapper.get('[aria-label="删除版本"]')
    expect(action.attributes('disabled')).toBeUndefined()
    expect(action.attributes('title')).toContain('被训练任务引用的版本无法删除')
  })

  it('keeps the unreferenced version view free of redundant banners', async () => {
    const { wrapper } = await mountPanel()

    expect(wrapper.find('[data-test="env-preset-referenced-warning"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('环境预设版本不可编辑')
  })

  it('permits new-version and wheelhouse-build controls without granting version deletion', async () => {
    const { wrapper } = await mountPanel({ canWrite: true })

    expect(buttonWithText(wrapper, '新版本').exists()).toBe(true)
    expect(buttonWithText(wrapper, '构建 wheel 缓存').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('删除版本')
  })

  it('reloads and selects the newest version after a parent refresh signal', async () => {
    const { get, wrapper } = await mountPanel()

    await buttonWithText(wrapper, 'v1').trigger('click')
    expect(buttonWithText(wrapper, 'v1').attributes('aria-pressed')).toBe('true')

    await wrapper.setProps({ refreshKey: 1 })
    await flushPromises()

    expect(get).toHaveBeenCalledTimes(2)
    expect(buttonWithText(wrapper, 'v2').attributes('aria-pressed')).toBe('true')
  })

  it('guards duplicate wheelhouse build submissions while the first request is in flight', async () => {
    let resolvePost: (value: unknown) => void = () => {}
    const post = vi.fn(() => new Promise((resolve) => { resolvePost = resolve }))
    const { wrapper } = await mountPanel({ canWrite: true, post })
    const buildButton = buttonWithText(wrapper, '构建 wheel 缓存')

    await buildButton.trigger('click')
    await flushPromises()
    await buildButton.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith(
      '/api/plugins/training-core/env-presets/preset-1/versions/version-2/wheelhouse/build',
      { force: true },
      expect.objectContaining({ suppressErrorToast: true }),
    )

    resolvePost({ status: 1, data: { status: 'pending' } })
    await flushPromises()
  })

  it('opens the build log dialog right after a wheelhouse build is submitted', async () => {
    const post = vi.fn(async () => ({ status: 1, data: { id: 'build-1', status: 'pending' } }))
    const { wrapper } = await mountPanel({ canWrite: true, post })
    expect(wrapper.find('[data-test="wheelhouse-log-dialog"]').exists()).toBe(false)

    await buttonWithText(wrapper, '构建 wheel 缓存').trigger('click')
    await flushPromises()

    // 提交成功必须自动打开日志弹窗，否则用户看不到任何构建进展。
    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-test="wheelhouse-log-dialog"]').exists()).toBe(true)
  })

  it('emits the selected immutable spec for copy-as-new-version without exposing internals', async () => {
    const { wrapper } = await mountPanel({ canWrite: true })

    await buttonWithText(wrapper, '复制此版本').trigger('click')

    const emitted = wrapper.emitted('copyVersion')
    expect(emitted).toHaveLength(1)
    expect(emitted?.[0]?.[0]).toEqual({
      preset: { id: 'preset-1', name: 'PyTorch CUDA', archived: false },
      spec: {
        python_version: '3.11',
        platform: 'linux',
        architecture: 'x86_64',
        cuda_version: '12.4',
        environment_variable_names: [],
        requirements_text: 'torch==2.4\ntransformers==4.44\n',
      },
    })
  })

  it('renders a localized retry state when the version list fails', async () => {
    const get = vi.fn()
      .mockRejectedValueOnce(new Error('service unavailable'))
      .mockResolvedValueOnce({ status: 1, data: { list: [], currentPage: 1, maxPage: 0 } })
    const { wrapper } = await mountPanel({ get })

    expect(wrapper.text()).toContain('版本加载失败，请重试。')
    await buttonWithText(wrapper, '重试').trigger('click')
    await flushPromises()

    expect(get).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('此预设还没有版本')
  })
})
