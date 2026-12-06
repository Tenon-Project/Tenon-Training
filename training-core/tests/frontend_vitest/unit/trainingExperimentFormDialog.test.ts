import { mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import TrainingExperimentFormDialog from '../../../frontend/TrainingExperimentFormDialog.vue'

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
  VDialog: {
    props: {
      modelValue: Boolean,
      persistent: Boolean,
    },
    emits: ['update:modelValue'],
    template: '<div v-if="modelValue" role="dialog" :data-persistent="persistent ? \'true\' : \'false\'"><slot /></div>',
  },
  VDivider: { template: '<hr />' },
  VIcon: { props: ['icon'], template: '<i :data-icon="icon" />' },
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
    description: '',
  }
}

function mountHarness(options: { submitting?: boolean; submit?: ReturnType<typeof vi.fn> } = {}) {
  const submit = options.submit || vi.fn()
  const Harness = defineComponent({
    components: { TrainingExperimentFormDialog },
    setup() {
      const open = ref(true)
      const form = ref(defaultForm())
      const submitting = ref(Boolean(options.submitting))
      return { open, form, submitting, submit }
    },
    template: `
      <TrainingExperimentFormDialog
        v-model="open"
        v-model:form="form"
        :submitting="submitting"
        @submit="submit"
      />
    `,
  })
  const wrapper = mount(Harness, { global: { stubs } })
  return { wrapper, submit }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().trim() === text)
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

describe('TrainingExperimentFormDialog', () => {
  it('renders the create form without initial validation errors', () => {
    const { wrapper } = mountHarness()

    expect(wrapper.text()).toContain('新建实验')
    expect(wrapper.text()).not.toContain('实验名称必填')
    expect(wrapper.find('[role="dialog"]').attributes('data-persistent')).toBe('true')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
  })

  it('emits submit when the required name is valid', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await wrapper.find('[data-test="training-experiment-name"]').setValue('ResNet 基线实验')
    await wrapper.find('[data-test="training-experiment-description"]').setValue('验证基线训练任务。')
    await findButtonByText(wrapper, '保存').trigger('click')

    expect(submit).toHaveBeenCalledTimes(1)
  })

  it('shows validation errors for the required name', async () => {
    const { wrapper } = mountHarness()

    await wrapper.find('[data-test="training-experiment-name"]').setValue('临时实验')
    await wrapper.find('[data-test="training-experiment-name"]').setValue('')

    expect(wrapper.text()).toContain('实验名称必填')
    expect(wrapper.text()).not.toContain('Git Commit')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
  })

  it('closes from the cancel action without submitting', async () => {
    const submit = vi.fn()
    const { wrapper } = mountHarness({ submit })

    await findButtonByText(wrapper, '取消').trigger('click')

    expect(submit).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })

  it('disables fields and actions while submitting', async () => {
    const { wrapper, submit } = mountHarness({ submitting: true })

    expect(wrapper.findAll('input').every((input) => input.attributes('disabled') !== undefined)).toBe(true)
    expect(wrapper.find('textarea').attributes('disabled')).toBeDefined()
    expect(findButtonByText(wrapper, '取消').attributes('disabled')).toBeDefined()
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()

    await findButtonByText(wrapper, '取消').trigger('click')

    expect(submit).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
  })
})
