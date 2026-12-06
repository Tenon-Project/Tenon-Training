import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { describe, expect, it } from 'vitest'
import WorkspaceStopConfirmDialog from '../../frontend/components/WorkspaceStopConfirmDialog.vue'
import zhCNMessages from '../../frontend/i18n/zh-CN.json'

const i18n = createI18n({
  legacy: false,
  locale: 'zh-CN',
  fallbackLocale: 'zh-CN',
  messages: { 'zh-CN': zhCNMessages },
})

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button v-bind="$attrs" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VCheckbox: {
    props: ['modelValue', 'label'],
    emits: ['update:modelValue'],
    template: '<input type="checkbox" :checked="modelValue" :aria-label="label" @change="$emit(\'update:modelValue\', $event.target.checked)" />',
  },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VSpacer: passThrough,
}

const baseWorkspace = {
  id: '76805f10-386a-46b1-b94e-eddf28a813b4',
  name: 'dirty-workspace',
  state: 'running',
  dirty_state: 'dirty' as const,
  unsaved_file_count: 3,
  git_change_count: 2,
  active_terminal_count: 1,
  active_task_count: 0,
  debug_active: false,
  idle_deadline: null,
  max_run_deadline: null,
}

function mountDialog(options: {
  modelValue?: boolean
  workspace?: typeof baseWorkspace | null
  loading?: boolean
  forced?: boolean
} = {}) {
  const wrapper = mount(WorkspaceStopConfirmDialog, {
    props: {
      modelValue: options.modelValue !== false,
      workspace: options.workspace ?? baseWorkspace,
      loading: options.loading ?? false,
      forced: options.forced ?? false,
    },
    global: { stubs, plugins: [i18n] },
  })
  return wrapper
}

describe('WorkspaceStopConfirmDialog', () => {
  it('shows recoverable and non-recoverable state distinctions', () => {
    const wrapper = mountDialog()
    const text = wrapper.text()
    expect(text).toContain('已保存文件和 Git working tree')
    expect(text).toContain('.git 历史')
    expect(text).toContain('终端进程')
    expect(text).toContain('调试会话')
    expect(text).toContain('后台进程')
  })

  it('warns about active tasks and recommends submitting as training job', () => {
    const wrapper = mountDialog({
      workspace: { ...baseWorkspace, active_task_count: 2 },
    })
    const text = wrapper.text()
    expect(text).toContain('2 个活动任务')
    expect(text).toContain('提交为训练任务或受控后台任务')
  })

  it('requires acknowledgement when there are unsaved changes', async () => {
    const wrapper = mountDialog()
    const confirmBtn = wrapper.findAll('button').find(b => b.text().includes('确认停止'))!
    expect(confirmBtn.attributes('disabled')).toBeDefined()

    const checkbox = wrapper.get('input[type="checkbox"]')
    await checkbox.setValue(true)

    expect(confirmBtn.attributes('disabled')).toBeUndefined()
  })

  it('emits confirm when acknowledgement is set and confirm clicked', async () => {
    const wrapper = mountDialog()
    await wrapper.get('input[type="checkbox"]').setValue(true)
    const confirmBtn = wrapper.findAll('button').find(b => b.text().includes('确认停止'))!
    await confirmBtn.trigger('click')
    expect(wrapper.emitted('confirm')).toHaveLength(1)
  })

  it('does not require acknowledgement for a clean workspace', () => {
    const wrapper = mountDialog({
      workspace: { ...baseWorkspace, dirty_state: 'clean', unsaved_file_count: 0, git_change_count: 0 },
    })
    const confirmBtn = wrapper.findAll('button').find(b => b.text().includes('确认停止'))!
    expect(confirmBtn.attributes('disabled')).toBeUndefined()
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
  })

  it('shows forced stop warning when forced and dirty', () => {
    const wrapper = mountDialog({ forced: true })
    const alert = wrapper.get('[role="alert"]')
    expect(alert.text()).toContain('强制停止')
    expect(alert.text()).toContain('未保存的修改可能丢失')
  })

  it('treats reached max_run_deadline as forced stop', () => {
    const past = new Date(Date.now() - 60_000).toISOString()
    const wrapper = mountDialog({
      workspace: { ...baseWorkspace, max_run_deadline: past },
    })
    const alerts = wrapper.findAll('[role="alert"]')
    const forcedAlert = alerts.find(a => a.text().includes('强制停止'))
    expect(forcedAlert).toBeDefined()
  })

  it('emits update:modelValue false when cancel clicked', async () => {
    const wrapper = mountDialog()
    const cancelBtn = wrapper.findAll('button').find(b => b.text().includes('取消'))!
    await cancelBtn.trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[false]])
  })
})
