import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import EditorOpenProgressDialog from '../../frontend/components/EditorOpenProgressDialog.vue'

const stubs = {
  VBtn: {
    emits: ['click'],
    template: '<button v-bind="$attrs" @click="$emit(\'click\')"><slot /></button>',
  },
  VAlert: { template: '<div v-bind="$attrs"><slot /></div>' },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
  VIcon: { template: '<i><slot /></i>' },
  VSpacer: { template: '<span />' },
}

describe('EditorOpenProgressDialog', () => {
  it('renders an actionable quota link only when authorized and preserves alert semantics', async () => {
    const wrapper = mount(EditorOpenProgressDialog, {
      props: { modelValue: true, step: 1, showPrivacyHint: false, errorMessage: '存储额度不足', quotaSettings: true, canRetry: true },
      global: { stubs },
    })
    expect(wrapper.get('[role="alert"]').text()).toContain('存储额度不足')
    expect(wrapper.get('[href="/plugins/training-core/pools/users"]').attributes('rel')).toContain('noopener')
    expect(wrapper.text()).toContain('重试')
    await wrapper.setProps({ quotaSettings: false })
    expect(wrapper.find('[href="/plugins/training-core/pools/users"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the required stage labels, privacy hint, close action and cancel action', async () => {
    const wrapper = mount(EditorOpenProgressDialog, {
      props: { modelValue: true, step: 2, showPrivacyHint: true },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('正在打开编辑器')
    expect(wrapper.text()).toContain('准备环境')
    expect(wrapper.text()).toContain('恢复会话')
    expect(wrapper.text()).toContain('连接服务')
    expect(wrapper.text()).toContain('就绪')
    expect(wrapper.text()).toContain('私有 · 仅本人可见')
    expect(wrapper.get('button[aria-label="关闭"]').exists()).toBe(true)

    await wrapper.get('footer button').trigger('click')
    expect(wrapper.emitted('cancel')).toHaveLength(1)
  })
})

it('shows the truthful indeterminate image preparation status ahead of storage recovery copy', async () => {
  const wrapper = mount(EditorOpenProgressDialog, {
    props: { modelValue: true, step: 1, showPrivacyHint: false, storageRecovery: true, imagePreparing: true },
    global: { stubs },
  })
  expect(wrapper.get('[role="status"]').text()).toContain('镜像就绪后才会分配运行资源')
  expect(wrapper.text()).not.toContain('磁盘空间已超出新配额')
  wrapper.unmount()
})

it('updates the original dialog using real startup milestones and offers an explicit open after readiness', async () => {
  const wrapper = mount(EditorOpenProgressDialog, { props: { modelValue: true, step: 1, showPrivacyHint: false }, global: { stubs } })
  expect(wrapper.get('[role="status"]').text()).toContain('正在检查权限')
  await wrapper.setProps({ step: 2 })
  expect(wrapper.get('[role="status"]').text()).toContain('正在创建或恢复工作区')
  await wrapper.setProps({ step: 3 })
  expect(wrapper.get('[role="status"]').text()).toContain('正在验证编辑器访问')
  await wrapper.setProps({ step: 4, ready: true })
  expect(wrapper.get('[role="status"]').text()).toContain('工作区已就绪')
  await wrapper.findAll('footer button')[0].trigger('click')
  expect(wrapper.emitted('openEditor')).toHaveLength(1)
  expect(wrapper.findAll('footer button').map(button => button.text())).toEqual(['打开编辑器', '取消'])
  wrapper.unmount()
})

it.each([
  { imagePreparing: true },
  { storageRecovery: true, storageRecoveryVerification: true },
  { storageRecovery: true, storageRecoveryVerification: false },
  { showPrivacyHint: true },
])('keeps the hint icon next to its title and never renders a wait counter (%j)', props => {
  const wrapper = mount(EditorOpenProgressDialog, {
    props: { modelValue: true, step: 2, showPrivacyHint: false, ...props },
    global: { stubs },
  })
  const hint = wrapper.get('.editor-open-progress-dialog__privacy')
  const title = hint.get('strong.editor-open-progress-dialog__hint-title')
  expect(title.get('i').attributes('aria-hidden')).toBe('true')
  expect(title.get('span').text().length).toBeGreaterThan(0)
  expect(hint.get('p').element.parentElement).toBe(hint.element)
  expect(wrapper.find('.editor-open-progress-dialog__elapsed').exists()).toBe(false)
  expect(wrapper.text()).not.toMatch(/已等待|Waiting for \d+ s/)
  wrapper.unmount()
})
