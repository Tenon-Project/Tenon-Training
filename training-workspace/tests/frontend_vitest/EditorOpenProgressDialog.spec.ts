import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import EditorOpenProgressDialog from '../../frontend/components/EditorOpenProgressDialog.vue'

const stubs = {
  VBtn: {
    emits: ['click'],
    template: '<button v-bind="$attrs" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
  VIcon: { template: '<i><slot /></i>' },
  VSpacer: { template: '<span />' },
}

describe('EditorOpenProgressDialog', () => {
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
