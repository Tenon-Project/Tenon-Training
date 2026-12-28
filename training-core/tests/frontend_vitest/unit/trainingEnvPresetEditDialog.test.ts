import { flushPromises, mount } from '@vue/test-utils'
import { computed, defineComponent, h, inject, provide, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import EnvPresetEditDialog from '@plugin/components/EnvPresetEditDialog.vue'

interface ToggleContext {
  value: ReturnType<typeof computed>
  select: (value: string) => void
}

const stubs = {
  VBtn: defineComponent({
    props: ['disabled', 'loading', 'ariaLabel', 'value'],
    emits: ['click'],
    setup(props, { emit, slots }) {
      const toggle = inject<ToggleContext | null>('testBtnToggle', null)
      return () => h('button', {
        type: 'button',
        'aria-label': props.ariaLabel,
        disabled: Boolean(props.disabled || props.loading),
        'data-active': toggle && props.value === toggle.value.value ? 'true' : undefined,
        onClick: () => {
          if (toggle && props.value !== undefined) toggle.select(String(props.value))
          emit('click')
        },
      }, slots.default?.())
    },
  }),
  VBtnToggle: defineComponent({
    props: ['modelValue'],
    emits: ['update:modelValue'],
    setup(props, { emit, slots }) {
      provide('testBtnToggle', {
        value: computed(() => props.modelValue),
        select: (value: string) => emit('update:modelValue', value),
      })
      return () => h('div', { role: 'group' }, slots.default?.())
    },
  }),
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<main><slot /></main>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VCheckbox: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'label'],
    emits: ['update:modelValue'],
    template: '<label><input v-bind="$attrs" type="checkbox" :checked="modelValue" :disabled="disabled" @change="$emit(\'update:modelValue\', $event.target.checked)" /><span>{{ label }}</span><slot /></label>',
  },
  VChip: {
    props: ['disabled'],
    emits: ['click'],
    template: '<span class="v-chip-stub" @click="!disabled && $emit(\'click\')"><slot /></span>',
  },
  VDialog: {
    props: {
      modelValue: Boolean,
      persistent: Boolean,
    },
    emits: ['update:modelValue'],
    template: '<div v-if="modelValue" role="dialog" :data-persistent="persistent ? \'true\' : \'false\'"><slot /></div>',
  },
  VDivider: { template: '<hr />' },
  VFileInput: {
    inheritAttrs: false,
    emits: ['update:modelValue'],
    template: '<input type="file" v-bind="$attrs" @change="$emit(\'update:modelValue\', Array.from($event.target.files || []))" />',
  },
  VIcon: { props: ['icon'], template: '<i :data-icon="icon"><slot /></i>' },
  VSelect: {
    inheritAttrs: false,
    props: ['modelValue', 'items', 'itemTitle', 'itemValue', 'disabled'],
    emits: ['update:modelValue'],
    template: `
      <select
        v-bind="$attrs"
        :value="modelValue || ''"
        :disabled="disabled"
        @change="$emit('update:modelValue', $event.target.value || null)"
      >
        <option value="">请选择</option>
        <option v-for="item in items" :key="item[itemValue]" :value="item[itemValue]">{{ item[itemTitle] }}</option>
      </select>
    `,
  },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'errorMessages'],
    emits: ['update:modelValue', 'blur'],
    template: '<div><input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" @blur="$emit(\'blur\')" /><span v-for="message in errorMessages" :key="message">{{ message }}</span></div>',
  },
  VTextarea: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'errorMessages'],
    emits: ['update:modelValue', 'blur'],
    template: '<div><textarea v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" @blur="$emit(\'blur\')" /><span v-for="message in errorMessages" :key="message">{{ message }}</span></div>',
  },
  // 插件代码编辑器由宿主组件提供，测试里替换成等价 textarea。
  PluginCodeEditor: {
    inheritAttrs: false,
    props: ['modelValue', 'readOnly', 'errorMessages'],
    emits: ['update:modelValue'],
    template: '<div><textarea v-bind="$attrs" :value="modelValue" :readonly="readOnly" @input="$emit(\'update:modelValue\', $event.target.value)" /><span v-for="message in errorMessages" :key="message">{{ message }}</span></div>',
  },
}

function createPostMock() {
  return vi.fn(async (url: string, body: Record<string, unknown> = {}) => {
    if (url.endsWith('/env-presets/create')) return { status: 1, data: { id: 'preset-1', ...body } }
    if (url.endsWith('/versions/create')) return { status: 1, data: { id: 'version-1', ...body } }
    return { status: 1, data: {} }
  })
}

function createGetMock(kinds: string[] = ['docker', 'venv']) {
  return vi.fn(async (url: string) => ({
    status: 1,
    data: {
      available_runner_kinds: kinds,
      list: [
        {
          id: 1,
          repository: 'registry.example.com/training/pytorch',
          tag: '2.2.2-cuda12.1',
          push_reference: 'registry.example.com/training/pytorch:2.2.2-cuda12.1',
          architecture: 'x86_64',
          digest: 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        },
      ],
    },
  }))
}

function mountHarness(options: {
  mode?: 'create' | 'new-version'
  preset?: Record<string, unknown> | null
  get?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
} = {}) {
  const post = options.post || createPostMock()
  const get = options.get || createGetMock()
  const notify = vi.fn()
  const saved = vi.fn()
  const openBuild = vi.fn()
  const open = ref(true)
  const Harness = defineComponent({
    components: { EnvPresetEditDialog },
    setup() {
      return {
        mode: options.mode || 'create',
        open,
        openBuild,
        preset: options.preset ?? null,
        saved,
      }
    },
    template: `
      <EnvPresetEditDialog
        v-model="open"
        :mode="mode"
        :preset="preset"
        project-id="project-1"
        @open-container-image-build="openBuild"
        @saved="saved"
      />
    `,
  })
  const wrapper = mount(Harness, {
    global: {
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { notify },
      },
      stubs,
    },
  })
  return { get, notify, openBuild, post, saved, wrapper, open }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

async function settleAsyncWork() {
  await flushPromises()
  await new Promise((resolve) => window.setTimeout(resolve, 0))
  await flushPromises()
}

describe('EnvPresetEditDialog', () => {
  it('collapses a long version title and resets expansion when reopened', async () => {
    const name = 'LongEnvironmentPresetName'.repeat(5)
    const { wrapper, open } = mountHarness({ mode: 'new-version', preset: { id: 'preset-1', name, kind: 'venv' } })
    await settleAsyncWork()
    const title = wrapper.get('.env-preset-dialog__title button')
    expect(title.attributes('title')).toContain(name)
    expect(title.attributes('aria-expanded')).toBe('false')
    await title.trigger('click')
    expect(title.attributes('aria-expanded')).toBe('true')
    await findButtonByText(wrapper, '取消').trigger('click')
    open.value = true
    await settleAsyncWork()
    expect(wrapper.get('.env-preset-dialog__title button').attributes('aria-expanded')).toBe('false')
    wrapper.unmount()
  })

  it('does not show or submit any runtime when no runner is registered', async () => {
    const { wrapper, post } = mountHarness({ get: createGetMock([]) })
    await settleAsyncWork()
    expect(wrapper.text()).not.toContain('Docker 容器')
    expect(wrapper.text()).not.toContain('Python venv')
    expect(wrapper.get('[data-test="env-preset-runner-state"]').text()).toContain('暂无可用运行环境')
    await wrapper.find('[data-test="env-preset-name"]').setValue('不可创建')
    expect(findButtonByText(wrapper, '保存预设').attributes('disabled')).toBeDefined()
    await findButtonByText(wrapper, '保存预设').trigger('click')
    expect(post).not.toHaveBeenCalled()
  })

  it('shows only the registered venv runner and does not query Docker images', async () => {
    const { wrapper, get } = mountHarness({ get: createGetMock(['venv']) })
    await settleAsyncWork()
    expect(wrapper.text()).not.toContain('Docker 容器')
    expect(findButtonByText(wrapper, 'Python venv').attributes('data-active')).toBe('true')
    expect(get.mock.calls.some(([url]) => url.includes('container-images'))).toBe(false)
    expect(wrapper.find('[data-test="env-preset-python-version"]').exists()).toBe(true)
  })

  it('renders the create docker form and loads container images', async () => {
    const { get, wrapper } = mountHarness()
    await settleAsyncWork()

    expect(wrapper.text()).toContain('新建环境预设')
    expect(wrapper.text()).toContain('Docker 容器')
    expect(wrapper.find('[role="dialog"]').attributes('data-persistent')).toBe('true')
    expect(findButtonByText(wrapper, '保存预设').attributes('disabled')).toBeDefined()
    expect(get).toHaveBeenCalledWith('/api/plugins/training-core/projects/project-1/container-images?limit=100', expect.objectContaining({ suppressErrorToast: true }))
  })

  it('shows required validation after touched fields are cleared', async () => {
    const { wrapper } = mountHarness()
    await settleAsyncWork()

    await wrapper.find('[data-test="env-preset-name"]').setValue('临时预设')
    await wrapper.find('[data-test="env-preset-name"]').setValue('')
    await wrapper.find('[data-test="env-preset-container-image-select"]').setValue('1')
    await wrapper.find('[data-test="env-preset-container-image-select"]').setValue('')

    expect(wrapper.text()).toContain('名称必填')
    expect(wrapper.text()).toContain('请选择已发布镜像')
    expect(findButtonByText(wrapper, '保存预设').attributes('disabled')).toBeDefined()
  })

  it('applies selected container image and saves a docker preset', async () => {
    const { post, saved, wrapper } = mountHarness()
    await settleAsyncWork()

    await wrapper.find('[data-test="env-preset-name"]').setValue('PyTorch CUDA')
    await wrapper.find('[data-test="env-preset-container-image-select"]').setValue('1')
    await settleAsyncWork()

    expect((wrapper.find('[data-test="env-preset-docker-image"]').element as HTMLInputElement).value)
      .toBe('registry.example.com/training/pytorch:2.2.2-cuda12.1')

    await findButtonByText(wrapper, '保存预设').trigger('click')
    await settleAsyncWork()

    expect(post).toHaveBeenCalledWith(expect.stringContaining('/env-presets/create'), expect.objectContaining({
      kind: 'docker',
      name: 'PyTorch CUDA',
      spec_json: expect.objectContaining({
        docker_image: 'registry.example.com/training/pytorch:2.2.2-cuda12.1',
      }),
    }), expect.objectContaining({
      headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^ui-env-preset-project-1-/) }),
    }))
    expect(saved).toHaveBeenCalledWith(expect.objectContaining({ id: 'preset-1' }))
  })

  it('saves a Python venv preset', async () => {
    const { post, saved, wrapper } = mountHarness()
    await settleAsyncWork()

    await wrapper.find('[data-test="env-preset-name"]').setValue('Python 训练环境')
    await findButtonByText(wrapper, 'Python venv').trigger('click')
    await wrapper.find('[data-test="env-preset-python-version"]').setValue('3.11')
    await wrapper.find('[data-test="env-preset-architecture"]').setValue('x86_64')
    await wrapper.find('[data-test="env-preset-env-allowlist"]').setValue('DATA_DIR, ASSETS_DIR, DATA_DIR')
    await wrapper.find('[data-test="env-preset-requirements"]').setValue('torch==2.2.2\ntransformers==4.41.2')
    await findButtonByText(wrapper, '保存预设').trigger('click')
    await settleAsyncWork()

    expect(post).toHaveBeenCalledWith(expect.stringContaining('/env-presets/create'), expect.objectContaining({
      kind: 'venv',
      name: 'Python 训练环境',
      spec_json: expect.objectContaining({
        python_version: '3.11',
        architecture: 'x86_64',
        isolation: { env_allowlist: ['DATA_DIR', 'ASSETS_DIR'] },
        requirements_text: 'torch==2.2.2\ntransformers==4.41.2',
      }),
    }), expect.objectContaining({
      headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^ui-env-preset-project-1-/) }),
    }))
    expect(saved).toHaveBeenCalled()
  })

  it('creates a new version for an existing preset', async () => {
    const { post, wrapper } = mountHarness({
      mode: 'new-version',
      preset: { id: 'preset-1', name: 'PyTorch CUDA', kind: 'docker' },
    })

    await settleAsyncWork()
    await wrapper.find('[data-test="env-preset-container-image-select"]').setValue('1')
    await findButtonByText(wrapper, '保存预设').trigger('click')
    await settleAsyncWork()

    expect(wrapper.text()).toContain('新版本 - PyTorch CUDA')
    expect(wrapper.find('[data-test="env-preset-name"]').exists()).toBe(false)
    expect(post).toHaveBeenCalledWith(expect.stringContaining('/env-presets/preset-1/versions/create'), expect.objectContaining({
      kind: 'docker',
      spec_json: expect.objectContaining({
        docker_image: 'registry.example.com/training/pytorch:2.2.2-cuda12.1',
      }),
    }), expect.objectContaining({
      headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^ui-env-version-preset-1-/) }),
    }))
  })

  it('keeps the dialog locked while saving', async () => {
    let resolvePost: (value: unknown) => void = () => {}
    const post = vi.fn(() => new Promise((resolve) => { resolvePost = resolve }))
    const { wrapper } = mountHarness({ post })

    await wrapper.find('[data-test="env-preset-name"]').setValue('慢速预设')
    await settleAsyncWork()
    await wrapper.find('[data-test="env-preset-container-image-select"]').setValue('1')
    await findButtonByText(wrapper, '保存预设').trigger('click')
    await flushPromises()

    expect(findButtonByText(wrapper, '取消').attributes('disabled')).toBeDefined()
    expect(findButtonByText(wrapper, '保存预设').attributes('disabled')).toBeDefined()
    expect(wrapper.find('button[aria-label="关闭"]').attributes('disabled')).toBeDefined()

    await findButtonByText(wrapper, '取消').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)

    resolvePost({ status: 1, data: { id: 'preset-1' } })
    await settleAsyncWork()
  })

  it('emits container image build navigation request', async () => {
    const { openBuild, wrapper } = mountHarness()
    await settleAsyncWork()

    await findButtonByText(wrapper, '构建新镜像').trigger('click')

    expect(openBuild).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })
})
