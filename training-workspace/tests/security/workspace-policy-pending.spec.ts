import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import WorkspacePolicyDialog from '../../frontend/components/WorkspacePolicyDialog.vue'

describe('运行策略在途事件保护', () => {
  it('绕过按钮disabled的重复事件也不能发出策略提交', async () => {
    const wrapper = mount(WorkspacePolicyDialog, {
      props: {
        modelValue: true,
        workspace: {
          id: '76805f10-386a-46b1-b94e-eddf28a813b4',
          name: 'policy-test', state: 'stopped', version: 1,
          owner_user_id: 7, project_name: '图像分类平台',
          idle_timeout_seconds: 1800, max_runtime_seconds: 43200,
        },
        templateLabel: 'PyTorch Runtime', policyName: '标准策略',
        stateLabel: '已停止', stateColor: 'default', loading: true,
      },
      global: { stubs: {
        VDialog: { template: '<div><slot /></div>' },
        VCard: { template: '<div><slot /></div>' },
        VCardTitle: { template: '<div><slot /></div>' },
        VCardText: { template: '<div><slot /></div>' },
        VCardActions: { template: '<div><slot /></div>' },
        VTable: { template: '<table><slot /></table>' },
        VBtn: { template: '<button><slot /></button>' },
        VTextField: { props: ['modelValue'], emits: ['update:modelValue'], template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', Number($event.target.value))" />' },
        VTextarea: { props: ['modelValue'], emits: ['update:modelValue'], template: '<textarea :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />' },
        VSelect: true, VChip: true, VIcon: true, VSpacer: true,
      } },
    })
    await wrapper.findAll('input')[0].setValue('90')
    await wrapper.find('textarea').setValue('空闲时长调整为九十分钟以支持数据处理。')
    const confirm = wrapper.findAll('button').find(button => button.text() === '应用策略调整')!
    await confirm.trigger('click')
    await confirm.trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()
    await wrapper.setProps({ loading: false })
    await confirm.trigger('click')
    expect(wrapper.emitted('submit')).toHaveLength(1)
    wrapper.unmount()
  })
})
