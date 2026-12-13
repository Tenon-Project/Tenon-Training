import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import WorkspaceAiGovernance from '../../frontend/WorkspaceAiGovernance.vue'
import WorkspaceProviderForm from '../../frontend/components/WorkspaceAiGovernance/WorkspaceProviderForm.vue'
import { workspaceErrorMessage } from '../../frontend/composables/useWorkspaceApi'

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  VAlert: passThrough,
  VDivider: passThrough,
  VSpacer: passThrough,
  VChip: passThrough,
  VIcon: { props: ['icon'], template: '<span />' },
  VExpansionPanels: passThrough,
  VExpansionPanel: passThrough,
  VExpansionPanelTitle: passThrough,
  VExpansionPanelText: passThrough,
  VTabs: passThrough,
  VTab: {
    props: ['value'],
    template: '<button type="button" data-testid="governance-tab" @click="$parent?.$emit?.(\'update:modelValue\', value)"><slot /></button>',
  },
  VWindow: passThrough,
  VWindowItem: {
    props: ['value', 'eager'],
    template: '<div><slot /></div>',
  },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue" data-testid="dialog"><slot /></div>',
  },
  VCheckbox: {
    props: ['modelValue', 'label'],
    emits: ['update:modelValue'],
    template: '<label><input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />{{ label }}</label>',
  },
  VBtn: {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VCol: passThrough,
  VContainer: passThrough,
  VRow: passThrough,
  VTable: passThrough,
  VSelect: {
    props: ['modelValue', 'items', 'itemTitle', 'itemValue', 'returnObject', 'errorMessages', 'label'],
    emits: ['update:modelValue'],
    template: '<button type="button" data-testid="select" :data-item-title="itemTitle" :data-item-value="itemValue" :data-error="errorMessages" @click="$emit(\'update:modelValue\', items?.[0]?.value)">{{ modelValue }}</button>',
  },
  VTextField: {
    props: ['modelValue', 'errorMessages', 'type', 'label'],
    emits: ['update:modelValue', 'blur'],
    template: '<div><input :type="type || \'text\'" :value="modelValue" :aria-label="label" @input="$emit(\'update:modelValue\', $event.target.value)" @blur="$emit(\'blur\')" /><span v-if="errorMessages" data-testid="field-error">{{ errorMessages }}</span></div>',
  },
  VCombobox: { props: ['modelValue'], template: '<input :value="modelValue" />' },
}

function mountPage(manage = true, invalidProviders = false) {
  const get = vi.fn(async (url: string) => {
    if (url.endsWith('/providers')) {
      if (invalidProviders) return { items: null }
      return {
        items: [{
          id: 'a',
          name: 'managed',
          state: 'active',
          protocol: 'openai_chat',
          max_concurrency: 4,
          base_url: 'https://gateway.example/v1',
          egress_policy: 'company-egress',
          timeout_seconds: 30,
          max_request_bytes: 4194304,
          max_response_bytes: 8388608,
          max_stream_seconds: 900,
          models_json: ['model'],
          config_revision: 1,
        }],
      }
    }
    if (url.endsWith('/pool-members')) {
      return {
        items: [{
          id: 'pm-1',
          provider_id: 'a',
          credential_id: 'c',
          priority: 100,
          max_concurrency: 4,
          rpm_limit: 0,
          tpm_limit: 0,
          state: 'active',
        }],
      }
    }
    if (url.endsWith('/sessions')) return { items: [{ id: 's', owner_user_id: 12, model_id: 'model', credential_source: 'platform', state: 'active' }] }
    if (url.endsWith('/platform-credentials')) return { items: [{ id: 'c', provider_id: 'a', state: 'active' }] }
    if (url.endsWith('/extensions/sources')) return { items: [{ id: 'source-a', name: 'company-extensions', state: 'active', version: 1 }] }
    if (url.endsWith('/credentials')) return { items: [{ id: 'u', provider_id: 'a', state: 'active', version: 1 }] }
    return { items: [{ id: 'u', owner_user_id: 12, input_tokens: 3, output_tokens: 4, cost_microunits: 5 }] }
  })
  const post = vi.fn(async (url: string) => {
    if (url.endsWith('/platform-credentials')) {
      return { status: 1, data: { id: 'c-new', provider_id: 'a', state: 'active' } }
    }
    return { status: 1, data: {} }
  })
  const put = vi.fn(async () => ({ status: 1, data: { id: 'a', state: 'active', config_revision: 2 } }))
  const del = vi.fn(async () => ({ status: 1, data: {} }))
  const wrapper = mount(WorkspaceAiGovernance, {
    global: {
      provide: {
        httpClient: { get, post, put, delete: del },
        pluginFrontendHost: { notify: vi.fn(), hasPermission: (permission: string) => manage || permission.endsWith('.inference.use') },
      },
      stubs,
    },
  })
  return { wrapper, get, post, put, del }
}

describe('WorkspaceAiGovernance', () => {
  it('does not expose generic transport errors as page text', () => {
    expect(workspaceErrorMessage({
      message: 'Network Error',
      response: { data: { message: 'Request failed with status code 502' } },
    }, '操作失败，请稍后重试')).toBe('操作失败，请稍后重试')
    expect(workspaceErrorMessage({ response: { data: { message: '凭据校验失败' } } })).toBe('凭据校验失败')
  })

  it('loads administrator-wide sessions, pool members, and usage through plugin endpoints', async () => {
    const { wrapper, get } = mountPage(true)
    await flushPromises()
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/providers')
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/sessions')
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/usage')
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/platform-credentials')
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/extensions/sources')
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/providers/a/pool-members')
    expect(wrapper.text()).toContain('全部推理会话')
    expect(wrapper.text()).toContain('全部用量')
    expect(wrapper.text()).toContain('OpenAI Chat')
    expect(wrapper.text()).toContain('公司模型池')
    expect(wrapper.text()).toContain('已启用')
    expect(wrapper.text()).toContain('并发池成员')
    expect(wrapper.text()).toContain('平台凭据 1')
    expect(wrapper.text()).not.toContain('credential_source')
  })

  it('hides governance controls from non-administrators', async () => {
    const { wrapper, get } = mountPage(false)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/providers')
    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/credentials')
    expect(wrapper.text()).toContain('仅管理员可管理')
    expect(wrapper.text()).not.toContain('默认模型提供方')
    expect(wrapper.find('[data-testid="governance-tab-providers"]').exists()).toBe(false)
  })

  it('uses provider IDs rather than option objects when opening and saving a personal BYOK', async () => {
    const { wrapper, post } = mountPage(false)
    await flushPromises()
    await wrapper.find('[data-testid="governance-add-byok-btn"]').trigger('click')
    await flushPromises()

    const dialog = wrapper.find('[data-testid="dialog"]')
    expect(dialog.exists()).toBe(true)
    const select = dialog.find('[data-testid="select"]')
    await select.trigger('click')
    expect((wrapper.vm as unknown as { byok: { providerId: string } }).byok.providerId).toBe('a')
    expect(select.attributes('data-item-title')).toBe('title')
    expect(select.attributes('data-item-value')).toBe('value')

    const keyInput = dialog.find('input[type="password"]')
    await keyInput.setValue('short')
    await dialog.findAll('button').find(btn => btn.text() === '保存')!.trigger('click')
    expect(post).not.toHaveBeenCalled()
    expect(dialog.text()).toContain('API Key 至少需要 8 个字符')

    await keyInput.setValue('sk-valid-user-key-123456')
    await dialog.findAll('button').find(btn => btn.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/credentials', expect.objectContaining({
      provider_id: 'a',
      api_key: 'sk-valid-user-key-123456',
    }))
  })

  it('requires confirmation before revoking a personal credential', async () => {
    const { wrapper, del } = mountPage(false)
    await flushPromises()
    const revokeBtn = wrapper.findAll('button').find(btn => btn.text() === '撤销')!
    await revokeBtn.trigger('click')
    await flushPromises()
    expect(del).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('确认撤销')

    const confirmBtn = wrapper.findAll('button').find(btn => btn.text() === '确认撤销')!
    await confirmBtn.trigger('click')
    await flushPromises()
    expect(del).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/credentials/u', {
      data: { expected_version: 1 },
    })
  })

  it('uses a structured provider dialog with inline validation and keeps extension artifacts read-only', async () => {
    const { wrapper } = mountPage(true)
    await flushPromises()
    expect(wrapper.findComponent(WorkspaceProviderForm).exists()).toBe(true)
    // 说明段已移除：仍断言制品不可手工编辑（无 JSON 输入、无 textarea）。
    expect(wrapper.text()).not.toContain('JSON')
    expect(wrapper.findAll('textarea')).toHaveLength(0)

    await wrapper.find('[data-testid="governance-create-provider-btn"]').trigger('click')
    await flushPromises()
    const formDialog = wrapper.findComponent(WorkspaceProviderForm)
    await formDialog.findAll('button').find(btn => btn.text() === '新增提供方')!.trigger('click')
    await flushPromises()
    expect(formDialog.text()).toContain('名称不能为空且不超过 63 个字符')
    expect(formDialog.text()).toContain('请输入有效的 API 根地址（http 或 https）')
  })

  it('saves a company API key and adds it to the provider pool in one step', async () => {
    const { wrapper, post } = mountPage(true)
    await flushPromises()
    await wrapper.find('[data-testid="governance-add-platform-key-btn"]').trigger('click')
    await flushPromises()

    const dialog = wrapper.find('[data-testid="dialog"]')
    await dialog.find('input[type="password"]').setValue('sk-company-pool-key-12345')
    await dialog.findAll('button').find(btn => btn.text().includes('保存并加入并发池'))!.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/platform-credentials', expect.objectContaining({
      provider_id: 'a',
      api_key: 'sk-company-pool-key-12345',
    }))
    expect(post).toHaveBeenCalledWith('/api/plugins/training-workspace/inference/pool-members', expect.objectContaining({
      provider_id: 'a',
      credential_id: 'c-new',
      max_concurrency: 4,
    }))
  })

  it('shows only pre-registered extension sources and never asks an administrator to type a SecretRef', async () => {
    const { wrapper } = mountPage(true)
    await flushPromises()

    expect(wrapper.text()).toContain('company-extensions')
    // 说明段已移除：仍断言不存在手填制品路径的输入绑定。
    expect(wrapper.html()).not.toContain('v-model="source')
  })

  it('does not turn a null list response into a false empty state', async () => {
    const { wrapper } = mountPage(true, true)
    await flushPromises()

    expect(wrapper.text()).toContain('配置数据响应无效，请重试')
    expect(wrapper.text()).toContain('重试')
    expect(wrapper.text()).not.toContain('暂无已登记提供方')
  })
})
