import { mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import WorkspacePolicyDialog, {
  type WorkspacePolicyWorkspace,
} from '../../frontend/components/WorkspacePolicyDialog.vue'

// 与 WorkspaceManager.spec.ts 保持一致的最小 Vuetify stub 集，
// 保证测试断言落在真实 DOM（input/select/textarea/button）上。
const passThrough = { template: '<div><slot /></div>' }

const VTextField = defineComponent({
  name: 'VTextField',
  props: ['modelValue', 'type', 'error', 'errorMessages'],
  emits: ['update:modelValue'],
  setup(props, { emit }) {
    return () => h('div', { class: 'stub-text-field' }, [
      h('input', {
        value: props.modelValue == null ? '' : String(props.modelValue),
        type: (props.type as string | undefined) ?? 'text',
        onInput: (event: Event) => emit('update:modelValue', (event.target as HTMLInputElement).value),
      }),
      props.error && props.errorMessages
        ? h('div', { class: 'stub-field-error' }, String(props.errorMessages))
        : null,
    ])
  },
})

const VTextarea = defineComponent({
  name: 'VTextarea',
  props: ['modelValue', 'error', 'errorMessages'],
  emits: ['update:modelValue'],
  setup(props, { emit }) {
    return () => h('div', { class: 'stub-textarea' }, [
      h('textarea', {
        value: (props.modelValue as string | undefined) ?? '',
        onInput: (event: Event) => emit('update:modelValue', (event.target as HTMLTextAreaElement).value),
      }),
      props.error && props.errorMessages
        ? h('div', { class: 'stub-field-error' }, String(props.errorMessages))
        : null,
    ])
  },
})

const VSelect = {
  props: ['items', 'modelValue'],
  emits: ['update:modelValue'],
  template: [
    '<div class="stub-select">',
    '  <select :value="modelValue ?? \'\'" @change="$emit(\'update:modelValue\', $event.target.value)">',
    '    <option v-for="item in items" :key="item.value" :value="item.value">{{ item.title }}</option>',
    '  </select>',
    '</div>',
  ].join('\n'),
}

const stubs = {
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'loading'],
    template: '<button v-bind="$attrs" :disabled="disabled || loading"><slot /></button>',
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VChip: passThrough,
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue" data-testid="policy-dialog"><slot /></div>',
  },
  VIcon: passThrough,
  VSelect,
  VSpacer: passThrough,
  VTable: passThrough,
  VTextField,
  VTextarea,
}

const workspace: WorkspacePolicyWorkspace = {
  id: '76805f10-386a-46b1-b94e-eddf28a813b4',
  name: 'liuying-vision-lab',
  state: 'running',
  version: 7,
  idle_timeout_seconds: 1800,
  max_runtime_seconds: 43200,
  owner_user_id: 12,
  owner_name: '刘颖',
  owner_email: 'liu.ying@corp.example',
  project_name: '图像分类平台',
}

function mountDialog(notify: ReturnType<typeof vi.fn> = vi.fn()) {
  const wrapper = mount(WorkspacePolicyDialog, {
    props: {
      modelValue: true,
      workspace,
      templateLabel: 'code-server v3',
      policyName: '标准策略',
      stateLabel: '运行中',
      stateColor: 'success',
      loading: false,
    },
    global: {
      provide: {
        pluginFrontendHost: { notify },
      },
      stubs,
    },
  })
  return { notify, wrapper }
}

function confirmButton(wrapper: ReturnType<typeof mountDialog>['wrapper']) {
  const button = wrapper.findAll('button').find(node => node.text().trim() === '应用策略调整')
  expect(button).toBeDefined()
  return button!
}

function policyChips(wrapper: ReturnType<typeof mountDialog>['wrapper']): string[] {
  const flex = wrapper.find('.policy-dialog__session-policy .d-flex')
  return Array.from(flex.element.children)
    .map(el => el.textContent ?? '')
    .map(text => text.trim())
    .filter(text => text.length > 0)
}

describe('WorkspacePolicyDialog（M21 调整会话运行策略）', () => {
  it('渲染会话信息、当前时长与初始目标值', () => {
    const { wrapper } = mountDialog()

    // 标题区仅保留会话状态；管理员边界由入口权限控制，不重复占用模态标题。
    expect(wrapper.find('.policy-dialog__title').text()).not.toContain('仅管理员')
    expect(wrapper.find('.policy-dialog__title').text()).toContain('运行中')
    // 会话信息：用户、邮箱、项目；内部会话 ID 不应回显到管理员 UI。
    const sessionCard = wrapper.find('.policy-dialog__session-card')
    expect(sessionCard.text()).toContain('刘颖')
    expect(sessionCard.text()).toContain('liu.ying@corp.example')
    expect(sessionCard.text()).toContain('图像分类平台')
    expect(sessionCard.text()).not.toContain(workspace.id)
    expect(sessionCard.find('code').exists()).toBe(false)
    expect(wrapper.find('button[aria-label="复制会话 ID"]').exists()).toBe(false)

    // 初始目标值：1800s → 30 分钟，43200s → 720 分钟
    const inputs = wrapper.findAll('input[type="number"]')
    expect(inputs.length).toBe(2)
    // happy-dom 对 number input 以数值形式暴露 value；这是组件的
    // 分钟数值契约，避免把测试绑死在 DOM 实现的字符串转换上。
    expect(inputs[0].element).toHaveValue(30)
    expect(inputs[1].element).toHaveValue(720)

    // 当前策略列：30 分钟 / 12 小时
    const rows = wrapper.findAll('tbody tr')
    expect(rows.length).toBe(3)
    expect(rows[0].text()).toContain('30 分钟')
    expect(rows[1].text()).toContain('12 小时')
    // 运行配置只读展示模板标签
    expect(rows[2].text()).toContain('code-server v3')

    // 无变更时目标 chip 沿用当前策略名
    const chips = policyChips(wrapper)
    expect(chips[0]).toBe('标准策略')
    expect(chips[1]).toBe('标准策略')
  })

  it('无变更时禁用确认按钮，修改后启用', async () => {
    const { wrapper } = mountDialog()

    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()

    const idleInput = wrapper.findAll('input[type="number"]')[0]
    await idleInput.setValue('90')
    expect(confirmButton(wrapper).attributes('disabled')).toBeUndefined()
  })

  it('单位切换按小时 ×60 换算，目标 chip 与可提交状态联动', async () => {
    const { wrapper } = mountDialog()

    const maxInput = wrapper.findAll('input[type="number"]')[1]
    const maxUnit = wrapper.findAll('select')[1]

    // 720 分钟切到小时后语义变为 720 小时（43200 分钟），不再等于当前值
    await maxUnit.setValue('hours')
    expect(confirmButton(wrapper).attributes('disabled')).toBeUndefined()
    expect(policyChips(wrapper)[1]).toBe('自定义策略')

    // 12 小时 = 720 分钟，恢复与当前 43200 秒一致，确认按钮重新禁用
    await maxInput.setValue('12')
    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()
  })

  it('范围与必填校验失败时展示错误且不 emit', async () => {
    const { wrapper } = mountDialog()
    const idleInput = wrapper.findAll('input[type="number"]')[0]
    const maxInput = wrapper.findAll('input[type="number"]')[1]

    await idleInput.setValue('4')
    expect(wrapper.findAll('tbody tr')[0].find('.stub-field-error').text()).toBe('空闲超时需在 5–1440 分钟之间')
    await confirmButton(wrapper).trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()

    await idleInput.setValue('')
    expect(wrapper.findAll('tbody tr')[0].find('.stub-field-error').text()).toBe('请填写空闲超时')
    await confirmButton(wrapper).trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()

    await idleInput.setValue('30')
    await maxInput.setValue('20')
    const maxRow = wrapper.findAll('tbody tr')[1]
    expect(maxRow.find('.stub-field-error').text()).toBe('最长运行时长需在 30–4320 分钟之间')
    await confirmButton(wrapper).trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()
  })

  it('调整原因按 必填 → 过短 → 合法 的链路校验，合法时 trim 后 emit', async () => {
    const { wrapper } = mountDialog()
    const idleInput = wrapper.findAll('input[type="number"]')[0]
    const reasonArea = wrapper.find('textarea')
    const confirm = confirmButton(wrapper)

    // 原因输入前错误不显示
    expect(wrapper.find('.stub-field-error').exists()).toBe(false)

    await idleInput.setValue('90')
    await confirm.trigger('click')
    expect(wrapper.find('.stub-textarea').find('.stub-field-error').text()).toBe('请填写调整原因')
    expect(wrapper.emitted('submit')).toBeUndefined()

    await reasonArea.setValue('调整一下')
    await confirm.trigger('click')
    expect(wrapper.find('.stub-textarea').find('.stub-field-error').text()).toBe('调整原因至少 10 个字')
    expect(wrapper.emitted('submit')).toBeUndefined()

    await reasonArea.setValue('  需要延长空闲超时以支持长时间批处理任务  ')
    await confirm.trigger('click')
    expect(wrapper.emitted('submit')).toEqual([[
      {
        idleTimeoutMinutes: 90,
        maxRuntimeMinutes: 720,
        reason: '需要延长空闲超时以支持长时间批处理任务',
      },
    ]])
  })

  it('关闭按钮 emit update:modelValue(false)', async () => {
    const { wrapper } = mountDialog()

    await wrapper.find('button[aria-label="关闭"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[false]])
  })
})
