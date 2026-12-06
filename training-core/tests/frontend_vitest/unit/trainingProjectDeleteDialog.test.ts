import { mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import TrainingProjectDeleteDialog from '../../../frontend/TrainingProjectDeleteDialog.vue'

const stubs = {
  VAlert: {
    props: ['type'],
    template: '<aside :data-type="type"><slot name="prepend" /><slot /></aside>',
  },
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
}

function mountHarness(options: {
  deleting?: boolean
  projectName?: string
  result?: Record<string, unknown> | null
  confirm?: ReturnType<typeof vi.fn>
} = {}) {
  const confirm = options.confirm || vi.fn()
  const Harness = defineComponent({
    components: { TrainingProjectDeleteDialog },
    setup() {
      const open = ref(true)
      const deleting = ref(Boolean(options.deleting))
      const result = ref(options.result ?? null)
      return {
        confirm,
        deleting,
        open,
        projectName: options.projectName || 'ResNet 图像分类基线项目',
        result,
      }
    },
    template: `
      <TrainingProjectDeleteDialog
        v-model="open"
        :deleting="deleting"
        :project-name="projectName"
        :result="result"
        @confirm="confirm"
      />
    `,
  })
  const wrapper = mount(Harness, { global: { stubs } })
  return { wrapper, confirm }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().trim() === text)
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

describe('TrainingProjectDeleteDialog', () => {
  it('renders the destructive confirmation content', () => {
    const { wrapper } = mountHarness()

    expect(wrapper.text()).toContain('删除训练项目')
    expect(wrapper.text()).toContain('ResNet 图像分类基线项目')
    expect(wrapper.text()).toContain('审批结果状态')
    expect(wrapper.find('[role="dialog"]').attributes('data-persistent')).toBe('true')
    expect(findButtonByText(wrapper, '提交删除').attributes('disabled')).toBeUndefined()
  })

  it('emits confirm from the submit action', async () => {
    const confirm = vi.fn()
    const { wrapper } = mountHarness({ confirm })

    await findButtonByText(wrapper, '提交删除').trigger('click')

    expect(confirm).toHaveBeenCalledTimes(1)
  })

  it('closes from cancel without confirming', async () => {
    const confirm = vi.fn()
    const { wrapper } = mountHarness({ confirm })

    await findButtonByText(wrapper, '取消').trigger('click')

    expect(confirm).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })

  it('disables close and submit actions while deleting', async () => {
    const confirm = vi.fn()
    const { wrapper } = mountHarness({ deleting: true, confirm })

    expect(findButtonByText(wrapper, '取消').attributes('disabled')).toBeDefined()
    expect(findButtonByText(wrapper, '提交删除').attributes('disabled')).toBeDefined()
    expect(wrapper.find('button[aria-label="关闭"]').attributes('disabled')).toBeDefined()

    await findButtonByText(wrapper, '提交删除').trigger('click')
    await findButtonByText(wrapper, '取消').trigger('click')

    expect(confirm).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
  })

  it('formats approval result states', () => {
    const { wrapper } = mountHarness({
      result: {
        deleted: false,
        state: 'pending_approval',
        approval_id: 'apv-training-2026-0001',
      },
    })

    expect(wrapper.text()).toContain('审批结果状态：等待审批')
    expect(wrapper.text()).toContain('删除请求已提交，请等待审批结果。')
    expect(wrapper.text()).not.toContain('apv-training-2026-0001')
  })
})
