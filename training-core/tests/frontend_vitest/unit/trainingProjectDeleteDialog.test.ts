import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import TrainingProjectDeleteDialog from '@plugin/TrainingProjectDeleteDialog.vue'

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
  VProgressLinear: { template: '<div />' },
  VIcon: { props: ['icon'], template: '<i :data-icon="icon" />' },
}

function mountHarness(options: {
  deleting?: boolean
  projectName?: string
  result?: Record<string, unknown> | null
  confirm?: ReturnType<typeof vi.fn>
  blockers?: string[]
  previewToken?: string | null
  unknown?: boolean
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
        project-id="project-1"
        :result="result"
        @confirm="confirm"
      />
    `,
  })
  const wrapper = mount(Harness, { global: { stubs, provide: { httpClient: { get: vi.fn().mockResolvedValue({ project_id: 'project-1', project_name: 'ResNet 图像分类基线项目', groups: [{key: 'datasets', count: 2, items: [{id:'one',name:'真实数据集'}], remaining: 1}, ...(options.unknown ? [{key:'workspaces', count:0, items:[], remaining:0, unknown:true}] : [])], storage:{logical_bytes:'1024',reserved_bytes:'2048',allocated_bytes:'4096',observed_physical_bytes:null,physical_release_known:false,workspace_count:0, uncertain_usage_bytes: options.unknown ? '10240' : '0'}, blockers: options.blockers ?? [], preview_token: options.previewToken === undefined ? 'preview-token' : options.previewToken, expires_in_seconds: 120 }) } } } })
  return { wrapper, confirm }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().trim() === text)
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

describe('TrainingProjectDeleteDialog', () => {
  it('renders the destructive confirmation content', async () => {
    const { wrapper } = mountHarness()

    expect(wrapper.text()).toContain('删除训练项目')
    expect(wrapper.text()).toContain('ResNet 图像分类基线项目')
    await flushPromises()
    expect(wrapper.text()).toContain('真实数据集')
    expect(wrapper.text()).toContain('1.0 KB')
    expect(wrapper.text()).not.toContain('当前审批状态将在提交后更新')
    expect(wrapper.find('[role="dialog"]').attributes('data-persistent')).toBe('true')
    expect(findButtonByText(wrapper, '提交删除').attributes('disabled')).toBeUndefined()
  })

  it('emits confirm from the submit action', async () => {
    const confirm = vi.fn()
    const { wrapper } = mountHarness({ confirm })

    await flushPromises()
    await findButtonByText(wrapper, '提交删除').trigger('click')

    expect(confirm).toHaveBeenCalledWith({ preview_token: 'preview-token' })
  })

  it('shows unknown resource counts and separately reports uncertain ledger usage', async () => {
    const { wrapper } = mountHarness({ unknown: true })
    await flushPromises()
    expect(wrapper.text()).toContain('workspaces (暂无法确认)')
    expect(wrapper.text()).toContain('尚无法确认可释放的用量')
    expect(wrapper.text()).toContain('10 KB')
    wrapper.unmount()
  })

  it('blocks submission when no authenticated preview token is available', async () => {
    const {wrapper,confirm} = mountHarness({ blockers: ['有运行任务'], previewToken: null })
    await flushPromises()
    expect(wrapper.text()).toContain('有运行任务')
    expect(findButtonByText(wrapper, '提交删除').attributes('disabled')).toBeDefined()
    await findButtonByText(wrapper, '提交删除').trigger('click')
    expect(confirm).not.toHaveBeenCalled()
    wrapper.unmount()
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

  it('allows closing the dialog once the backend confirms reclamation without resubmitting', async () => {
    const confirm = vi.fn()
    const { wrapper } = mountHarness({ deleting: true, confirm, result: { state: 'reclaiming' } })
    expect(findButtonByText(wrapper, '关闭').attributes('disabled')).toBeUndefined()
    expect(findButtonByText(wrapper, '提交删除').attributes('disabled')).toBeDefined()
    await findButtonByText(wrapper, '关闭').trigger('click')
    expect(confirm).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })

  it.each(['approved', 'awaiting_execution', 'reclaiming', 'deleted'])('does not render redundant progress messages for %s', (state) => {
    const { wrapper } = mountHarness({ result: { state } })
    expect(wrapper.find('.training-project-delete-dialog__result').exists()).toBe(false)
    wrapper.unmount()
  })

  it('preserves the actual failure reason', () => {
    const { wrapper } = mountHarness({ result: { state: 'failed', reason: '正在运行的任务' } })
    expect(wrapper.text()).toContain('正在运行的任务')
    expect(wrapper.find('.training-project-delete-dialog__result').attributes('data-type')).toBe('error')
    wrapper.unmount()
  })

  it('shows necessary pending approval guidance without a generic status caption', () => {
    const { wrapper } = mountHarness({
      result: {
        deleted: false,
        state: 'pending_approval',
        approval_id: 'apv-training-2026-0001',
      },
    })

    expect(wrapper.text()).toContain('等待审批')
    expect(wrapper.text()).not.toContain('审批结果状态')
    expect(wrapper.text()).toContain('删除请求已提交，请等待审批结果。')
    expect(wrapper.text()).not.toContain('apv-training-2026-0001')
  })
})
