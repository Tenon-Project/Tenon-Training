import { mount } from '@vue/test-utils'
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

function mountHarness(options: { submitting?: boolean; submit?: ReturnType<typeof vi.fn> } = {}) {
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
  const wrapper = mount(Harness, { global: { stubs } })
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
})
