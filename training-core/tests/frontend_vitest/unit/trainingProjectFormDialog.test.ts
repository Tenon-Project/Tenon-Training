import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import TrainingProjectFormDialog from '../../../frontend/TrainingProjectFormDialog.vue'

const stubs = {
  VBtn: {
    props: ['disabled', 'loading', 'ariaLabel'],
    emits: ['click'],
    template: '<button type="button" :aria-label="ariaLabel" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<main><slot /></main>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VAlert: { template: '<div role="alert"><slot /></div>' },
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
    template: '<input v-bind="$attrs" :value="modelValue" :disabled="disabled" :data-items="JSON.stringify(items || [])" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'error', 'errorMessages'],
    emits: ['update:modelValue'],
    template: '<div><input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" /><span v-if="error">{{ errorMessages }}</span></div>',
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
  submit?: ReturnType<typeof vi.fn>
  httpClient?: FakeHttpClient
} = {}) {
  const submit = options.submit || vi.fn()
  const Harness = defineComponent({
    components: { TrainingProjectFormDialog },
    setup() {
      const open = ref(true)
      const form = ref(defaultForm())
      const submitting = ref(Boolean(options.submitting))
      return { open, form, submitting, submit }
    },
    template: `
      <TrainingProjectFormDialog
        v-model="open"
        v-model:form="form"
        :submitting="submitting"
        @submit="submit"
      />
    `,
  })
  const provide = options.httpClient ? { httpClient: options.httpClient } : undefined
  const wrapper = mount(Harness, { global: { stubs, provide } })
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
    expect(wrapper.get('[data-test="training-project-image"]').attributes('placeholder')).toBe('training_core.projectForm.placeholders.defaultImage')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
  })

  it('emits submit when required fields are valid', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await wrapper.find('[data-test="training-project-name"]').setValue('图像训练项目')
    await wrapper.find('[data-test="training-project-quota"]').setValue('780')
    await findButtonByText(wrapper, '保存').trigger('click')

    expect(submit).toHaveBeenCalledTimes(1)
  })

  it('shows validation errors for invalid numeric fields', async () => {
    const { wrapper } = mountHarness()

    await wrapper.find('[data-test="training-project-name"]').setValue('图像训练项目')
    await wrapper.find('[data-test="training-project-quota"]').setValue('-1')
    await wrapper.find('[data-test="training-project-threshold"]').setValue('-2')

    expect(wrapper.text()).toContain('配额不能为负')
    expect(wrapper.text()).toContain('自动审批阈值不能为负')
    expect(wrapper.text()).not.toContain('节点组 ID')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
  })

  it('closes from the cancel action without submitting', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await findButtonByText(wrapper, '取消').trigger('click')

    expect(submit).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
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
  })

  it('keeps the default image input usable when the catalog fails to load', async () => {
    const httpClient = { get: vi.fn().mockRejectedValue(new Error('catalog unavailable')) }
    const { wrapper } = mountHarness({ httpClient })
    await flushPromises()

    expect(wrapper.text()).toContain('镜像目录加载失败，可直接输入镜像引用')

    await wrapper.get('[data-test="training-project-image"]').setValue('custom/private:tag')
    const state = wrapper.vm as unknown as { form: { default_image: string } }
    expect(state.form.default_image).toBe('custom/private:tag')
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
  })
})
