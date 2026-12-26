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
    expect(wrapper.text()).toContain('加载资源')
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
