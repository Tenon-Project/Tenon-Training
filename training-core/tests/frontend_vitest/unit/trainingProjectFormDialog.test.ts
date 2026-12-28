import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import TrainingProjectFormDialog from '../../../frontend/TrainingProjectFormDialog.vue'

const stubs = {
  VBtn: {
    props: ['disabled', 'loading', 'ariaLabel'],
    emits: ['click'],
    template: '<button type="button" :aria-label="ariaLabel" :disabled="disabled" :data-loading="String(Boolean(loading))" @click="$emit(\'click\', $event)"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<main><slot /></main>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VChip: {
    props: ['disabled', 'variant', 'color', 'ariaPressed', 'ariaLabel'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled" :aria-pressed="String(Boolean(ariaPressed))" :aria-label="ariaLabel" :data-variant="variant" :data-color="color" @click="$emit(\'click\')"><slot /></button>',
  },
  VDialog: {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<div v-if="modelValue" role="dialog"><slot /></div>',
  },
  VDivider: { template: '<hr />' },
  VIcon: { props: ['icon'], template: '<i :data-icon="icon" />' },
  VCombobox: {
    inheritAttrs: false,
    props: ['modelValue', 'items', 'disabled'],
    emits: ['update:modelValue'],
    template: '<input v-bind="$attrs" :value="modelValue ?? \'\'" :disabled="disabled" :data-items="JSON.stringify(items || [])" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'error', 'errorMessages'],
    emits: ['update:modelValue', 'blur'],
    template: '<div><input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" @blur="$emit(\'blur\', $event)" /><span v-if="error">{{ errorMessages }}</span></div>',
  },
  VTextarea: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled'],
    emits: ['update:modelValue'],
    template: '<textarea v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
}

function defaultForm() {
  return {
    name: '',
    slug: '',
    pool_total_gpu_hours: '0',
    agent_auto_approve_threshold_gpu_hours: '',
    default_image: '',
    group_id: '',
    description: '',
  }
}

interface FakeHttpClient {
  get: ReturnType<typeof vi.fn>
}

function mountHarness(options: {
  submitting?: boolean
  canConfigureQuota?: boolean
  submit?: ReturnType<typeof vi.fn>
  httpClient?: FakeHttpClient
  initialForm?: Partial<ReturnType<typeof defaultForm>>
} = {}) {
  const submit = options.submit || vi.fn()
  const Harness = defineComponent({
    components: { TrainingProjectFormDialog },
    setup() {
      const open = ref(true)
      const form = ref({ ...defaultForm(), ...(options.initialForm || {}) })
      const submitting = ref(Boolean(options.submitting))
      return { open, form, submitting, submit, canConfigureQuota: options.canConfigureQuota !== false }
    },
    template: `
      <TrainingProjectFormDialog
        v-model="open"
        v-model:form="form"
        :submitting="submitting"
        :can-configure-quota="canConfigureQuota"
        @submit="submit"
      />
    `,
  })
  const provide = options.httpClient ? { httpClient: options.httpClient } : undefined
  const wrapper = mount(Harness, { attachTo: document.body, global: { stubs, provide } })
  return { wrapper, submit }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().trim() === text)
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

describe('TrainingProjectFormDialog', () => {
  it('renders the create form without initial validation errors', () => {
    const { wrapper } = mountHarness()

    expect(wrapper.text()).toContain('新建训练项目')
    expect(wrapper.text()).not.toContain('项目名称必填')
    expect(wrapper.get('[data-test="training-project-image"]').attributes('placeholder')).toBe('选择或输入镜像引用，如 pytorch/pytorch:2.0-cuda11.8')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('emits submit when required fields are valid', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await wrapper.find('[data-test="training-project-name"]').setValue('图像训练项目')
    await wrapper.find('[data-test="training-project-quota"]').setValue('780')
    await findButtonByText(wrapper, '保存').trigger('click')

    expect(submit).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('shows validation errors for invalid numeric fields and backend constraints', async () => {
    const { wrapper } = mountHarness()

    await wrapper.find('[data-test="training-project-name"]').setValue('图像训练项目')
    await wrapper.find('[data-test="training-project-quota"]').setValue('-1')
    await wrapper.find('[data-test="training-project-threshold"]').setValue('-2')

    expect(wrapper.text()).toContain('配额不能为负')
    expect(wrapper.text()).toContain('自动审批阈值不能为负')
    expect(wrapper.text()).not.toContain('节点组 ID')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-test="training-project-quota"]').setValue('0.1234567')
    await wrapper.find('[data-test="training-project-threshold"]').setValue('1e5')
    expect(wrapper.text()).toContain('请输入非负数字（整数最多 12 位，小数最多 6 位）')
    expect(wrapper.text()).toContain('自动审批阈值应为非负数字（整数最多 12 位，小数最多 6 位）')

    await wrapper.find('[data-test="training-project-name"]').setValue('<bad>')
    expect(wrapper.text()).toContain('项目名称不能包含控制字符或 < > 符号')
    wrapper.unmount()
  })

  it('closes from the cancel action without submitting', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await findButtonByText(wrapper, '取消').trigger('click')

    expect(submit).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('lists published images as combobox options and accepts a custom reference', async () => {
    const httpClient = {
      get: vi.fn().mockResolvedValue({
        status: 1,
        data: {
          list: [{
            id: 'image-1',
            name: 'pytorch',
            repository: 'pytorch/pytorch',
            tag: '2.0',
            architecture: 'x86_64',
            push_reference: 'registry.local/pytorch/pytorch:2.0',
          }],
        },
      }),
    }
    const { wrapper } = mountHarness({ httpClient })
    await flushPromises()

    const input = wrapper.get('[data-test="training-project-image"]')
    expect(httpClient.get).toHaveBeenCalledWith(
      '/api/plugins/training-core/container-images?limit=100',
      { suppressErrorToast: true },
    )
    expect(input.attributes('data-items')).toContain('registry.local/pytorch/pytorch:2.0')
    expect(wrapper.find('[data-test="training-project-image-retry"]').exists()).toBe(false)

    await input.setValue('custom/private:tag')
    const state = wrapper.vm as unknown as { form: { default_image: string } }
    expect(state.form.default_image).toBe('custom/private:tag')
    wrapper.unmount()
  })

  it('keeps the default image input usable when the catalog fails to load and disables retry while submitting', async () => {
    const httpClient = { get: vi.fn().mockRejectedValue(new Error('catalog unavailable')) }
    const { wrapper } = mountHarness({ httpClient })
    await flushPromises()

    expect(wrapper.text()).toContain('镜像目录加载失败，可直接输入镜像引用')
    expect(wrapper.get('[data-test="training-project-image-retry"]').attributes('disabled')).toBeUndefined()

    await wrapper.get('[data-test="training-project-image"]').setValue('custom/private:tag')
    const state = wrapper.vm as unknown as { form: { default_image: string }; submitting: boolean }
    expect(state.form.default_image).toBe('custom/private:tag')

    state.submitting = true
    await flushPromises()
    expect(wrapper.get('[data-test="training-project-image-retry"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('reloads the image catalog from the retry action after a failure', async () => {
    const httpClient = {
      get: vi.fn()
        .mockRejectedValueOnce(new Error('catalog unavailable'))
        .mockResolvedValueOnce({
          status: 1,
          data: {
            list: [{
              repository: 'pytorch/pytorch',
              tag: '2.0',
              architecture: 'x86_64',
              push_reference: 'registry.local/pytorch/pytorch:2.0',
            }],
          },
        }),
    }
    const { wrapper } = mountHarness({ httpClient })
    await flushPromises()
    expect(wrapper.text()).toContain('镜像目录加载失败，可直接输入镜像引用')

    await wrapper.get('[data-test="training-project-image-retry"]').trigger('click')
    await flushPromises()

    expect(httpClient.get).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).not.toContain('镜像目录加载失败，可直接输入镜像引用')
    expect(wrapper.get('[data-test="training-project-image"]').attributes('data-items')).toContain('registry.local/pytorch/pytorch:2.0')
    wrapper.unmount()
  })

  it('fills GPU quota via quick preset chips with aria-pressed state and hides the zero-quota warning', async () => {
    const { wrapper } = mountHarness()

    expect(wrapper.find('[data-test="quota-zero-warning"]').exists()).toBe(true)
    const preset100 = wrapper.get('[data-test="training-project-quota-preset-100"]')
    expect(preset100.attributes('aria-pressed')).toBe('false')

    await preset100.trigger('click')
    const state = wrapper.vm as unknown as { form: { pool_total_gpu_hours: string } }
    expect(state.form.pool_total_gpu_hours).toBe('100')
    expect(wrapper.find('[data-test="quota-zero-warning"]').exists()).toBe(false)
    expect(preset100.attributes('data-variant')).toBe('tonal')
    expect(preset100.attributes('aria-pressed')).toBe('true')
    wrapper.unmount()
  })

  it('keeps advanced optional settings collapsed by default and expands automatically on threshold error', async () => {
    const { wrapper } = mountHarness()

    const details = wrapper.get('[data-test="training-project-advanced"]')
    expect(details.attributes('open')).toBeUndefined()

    await wrapper.find('[data-test="training-project-threshold"]').setValue('-5')
    expect(wrapper.text()).toContain('自动审批阈值不能为负')
    expect(details.attributes('open')).toBeDefined()
    wrapper.unmount()
  })

  it('shows configured optional field count in the advanced section summary', async () => {
    const { wrapper } = mountHarness()

    await wrapper.find('[data-test="training-project-slug"]').setValue('yolo-pedestrian')
    await wrapper.find('[data-test="training-project-threshold"]').setValue('50')

    expect(wrapper.get('[data-test="training-project-advanced-toggle"]').text()).toContain('已填写 2 项')
    wrapper.unmount()
  })

  it('prevents premature submission on Enter in name, combobox, and during IME composition', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await wrapper.find('[data-test="training-project-name"]').setValue('语音识别项目')
    await wrapper.find('[data-test="training-project-quota"]').setValue('50')

    // Pressing Enter in name moves focus to description instead of submitting
    const nameInput = wrapper.get('[data-test="training-project-name"]')
    await nameInput.trigger('keydown', { key: 'Enter', isComposing: false })
    expect(submit).not.toHaveBeenCalled()
    expect(document.activeElement?.id).toBe('training-project-description')

    // Form submit while combobox input is focused does not prematurely submit
    const imageInput = wrapper.get('[data-test="training-project-image"]').element as HTMLInputElement
    imageInput.focus()
    await wrapper.get('form').trigger('submit')
    expect(submit).not.toHaveBeenCalled()

    // Form submit during IME composition is ignored
    const quotaInput = wrapper.get('[data-test="training-project-quota"]').element as HTMLInputElement
    quotaInput.focus()
    await wrapper.get('form').trigger('compositionstart')
    await wrapper.get('form').trigger('submit')
    expect(submit).not.toHaveBeenCalled()
    await wrapper.get('form').trigger('compositionend')
    await wrapper.get('form').trigger('submit')
    expect(submit).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('reveals errors immediately when reopened with pre-filled invalid values', async () => {
    const { wrapper } = mountHarness({
      initialForm: {
        name: '已有草稿',
        pool_total_gpu_hours: '-10',
        agent_auto_approve_threshold_gpu_hours: '-3',
      },
    })

    expect(wrapper.text()).toContain('配额不能为负')
    expect(wrapper.text()).toContain('自动审批阈值不能为负')
    expect(wrapper.get('[data-test="training-project-advanced"]').attributes('open')).toBeDefined()
    wrapper.unmount()
  })

  it('does not show name-required error when blurring untouched autofocused name field', async () => {
    const { wrapper } = mountHarness()

    await wrapper.get('[data-test="training-project-name"]').trigger('blur')
    await wrapper.get('[data-test="training-project-quota-preset-100"]').trigger('click')
    expect(wrapper.text()).not.toContain('项目名称必填')
    wrapper.unmount()
  })

  it('disables image catalog refresh button natively while catalog request is loading', async () => {
    let resolveCatalog!: (value: unknown) => void
    const httpClient = {
      get: vi.fn(() => new Promise(resolve => { resolveCatalog = resolve })),
    }
    const { wrapper } = mountHarness({ httpClient })
    await flushPromises()

    const refreshBtn = wrapper.get('[data-test="training-project-image-refresh"]')
    expect(refreshBtn.attributes('disabled')).toBeDefined()

    resolveCatalog({ status: 1, data: { list: [] } })
    await flushPromises()
    expect(refreshBtn.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })
})

it('ordinary project creator cannot set any initial quota',async()=>{
  const {wrapper,submit}=mountHarness({canConfigureQuota:false,initialForm:{name:'普通项目',pool_total_gpu_hours:'999'}})
  await flushPromises()
  expect(wrapper.find('[data-test="training-project-quota"]').exists()).toBe(false)
  expect(wrapper.get('[data-test="project-create-quota-admin-only"]').text()).toContain('系统管理员')
  await wrapper.get('form').trigger('submit')
  expect(submit).toHaveBeenCalledTimes(1)
  wrapper.unmount()
})
