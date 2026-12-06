import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import RuntimeTemplateReleaseManager from '../../frontend/RuntimeTemplateReleaseManager.vue'
import { parseRuntimeReleaseList } from '../../frontend/composables/runtimeReleaseParsers'

const passThrough = { template: '<div><slot /></div>' }

function mountManager(permission = true, items: unknown = [{
      id: '1f9422a9-713d-4e30-9fad-4132965c32be',
      name: 'code-server',
      version: 7,
      image_digest: 'sha256:' + 'a'.repeat(64),
      architectures_json: ['x86_64'],
      template_definition_json: {
        lifecycle: 'persistent',
        startup_command: 'code-server --bind-addr 0.0.0.0:8080',
        health_check_path: '/healthz',
        editor: 'code-server',
        code_repository_integration: true,
      },
      rollout_state: 'active',
      vulnerability_state: 'clean',
      verified_at: '2026-07-16T00:00:00Z',
      rollback_target_id: null,
    }]) {
  const get = vi.fn(async (path: string) => {
    const release = Array.isArray(items) ? items.find(item => path.endsWith(`/${item.id}`)) : null
    return release ? { release, history: items } : { items }
  })
  const post = vi.fn(async () => ({}))
  const notify = vi.fn()
  return { get, post, notify, wrapper: mount(RuntimeTemplateReleaseManager, {
    global: {
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { hasPermission: () => permission, notify },
      },
      stubs: {
        VAlert: { template: '<div role="alert"><slot /><slot name="append" /></div>' },
        VBtn: { name: 'VBtn', props: ['disabled'], emits: ['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' },
        VCard: passThrough,
        VCardActions: passThrough,
        VCardText: passThrough,
        VCardTitle: passThrough,
        VChip: passThrough,
        VContainer: { template: '<main><slot /></main>' },
        VFileInput: { name: 'VFileInput', props: ['modelValue'], emits: ['update:modelValue'], template: '<input type="file" @change="$emit(\'update:modelValue\', $event.target.files[0])" />' },
        VIcon: passThrough,
        VNavigationDrawer: { props: ['modelValue'], template: '<aside v-if="modelValue"><slot /></aside>' },
        VProgressLinear: passThrough,
        VSelect: { props: ['modelValue', 'items'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><slot /></select>' },
        VTextField: { props: ['modelValue'], template: '<input :value="modelValue" />' },
        VSwitch: { props: ['modelValue'], template: '<input type="checkbox" :checked="modelValue" />' },
        VListItem: passThrough,
        VTable: passThrough,
      },
    },
  }) }
}

describe('RuntimeTemplateReleaseManager', () => {
  it('rejects repeated registration events while the first request is pending', async () => {
    const { post, wrapper } = mountManager()
    await flushPromises()
    await wrapper.findAll('button').find(item => item.text().trim() === '发布新版本')!.trigger('click')
    const file = new File(['{}'], 'release.json', { type: 'application/json' })
    Object.defineProperty(file, 'text', { value: async () => '{}' })
    wrapper.findComponent({ name: 'VFileInput' }).vm.$emit('update:modelValue', file)
    let finish: (() => void) | undefined
    post.mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve({}) }))
    await flushPromises()
    const submit = wrapper.findAllComponents({ name: 'VBtn' }).find(item => item.text().trim() === '登记发布包')!
    submit.vm.$emit('click')
    submit.vm.$emit('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('input[type="file"]').attributes('disabled')).toBeDefined()
    finish?.()
    await flushPromises()
  })

  it('keeps registration failures in the form and preserves the selected file for retry', async () => {
    const { post, notify, wrapper } = mountManager()
    await flushPromises()
    await wrapper.findAll('button').find(item => item.text().trim() === '发布新版本')!.trigger('click')
    const file = new File(['{}'], 'release.json', { type: 'application/json' })
    Object.defineProperty(file, 'text', { value: async () => '{"attestation":{},"signature":"invalid"}' })
    wrapper.findComponent({ name: 'VFileInput' }).vm.$emit('update:modelValue', file)
    await flushPromises()
    post.mockRejectedValueOnce({ response: { status: 400, data: { code: 'training_workspace.protocol_error', msg: 'release verification failed' } } })
    await wrapper.findAll('button').find(item => item.text().trim() === '登记发布包')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="runtime-release-registration-drawer"]').text()).toContain('运行环境模板发布操作失败，请重试')
    expect(wrapper.text()).not.toContain('release verification failed')
    expect(wrapper.findComponent({ name: 'VFileInput' }).props('modelValue')).toMatchObject({ name: 'release.json', type: 'application/json' })
    expect(notify).not.toHaveBeenCalled()
    expect(post).toHaveBeenCalledTimes(1)
  })

  it('rejects invalid JSON locally without submitting and clears the error on a new file', async () => {
    const { post, wrapper } = mountManager()
    await flushPromises()
    await wrapper.findAll('button').find(item => item.text().trim() === '发布新版本')!.trigger('click')
    const file = new File(['['], 'release.json', { type: 'application/json' })
    Object.defineProperty(file, 'text', { value: async () => '[' })
    wrapper.findComponent({ name: 'VFileInput' }).vm.$emit('update:modelValue', file)
    await flushPromises()
    await wrapper.findAll('button').find(item => item.text().trim() === '登记发布包')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('签名发布包格式无效')
    expect(post).not.toHaveBeenCalled()
    wrapper.findComponent({ name: 'VFileInput' }).vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(wrapper.text()).not.toContain('签名发布包格式无效')
  })

  it('shows verified release facts and requires a release package instead of manual JSON', async () => {
    const { get, wrapper } = mountManager()
    await flushPromises()

    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/runtime-template-releases')
    expect(wrapper.text()).toContain('运行环境模板发布')
    expect(wrapper.text()).toContain('code-server')
    expect(wrapper.text()).toContain('已发布')
    expect(wrapper.find('[data-test="runtime-release-detail-drawer"]').exists()).toBe(false)
    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('持久化')
    expect(wrapper.text()).toContain('/healthz')
    expect(wrapper.text()).toContain('已启用')
    expect(wrapper.text()).toContain('签名发布包')
    expect(wrapper.text()).not.toContain('JSON 文本')
    expect(wrapper.find('[data-test="runtime-release-detail-drawer"] input').exists()).toBe(false)
    expect(wrapper.find('.runtime-template-release-manager__desktop-table').exists()).toBe(true)
    expect(wrapper.find('.runtime-template-release-manager__template-picker').exists()).toBe(true)
    expect(wrapper.find('.runtime-template-release-manager__responsive-list').exists()).toBe(true)
    expect(wrapper.find('.runtime-template-release-manager__history-mobile').exists()).toBe(true)
    await wrapper.findAll('button').find(item => item.text().trim() === '发布新版本')?.trigger('click')
    await flushPromises()
    expect(wrapper.find('input[type="file"]').exists()).toBe(true)
    expect(wrapper.findAll('button').find(item => item.text().trim() === '登记发布包')?.attributes('disabled')).toBeDefined()
  })

  it('does not expose release management to users without the template permission', async () => {
    const { wrapper } = mountManager(false)
    await flushPromises()

    expect(wrapper.text()).toContain('没有管理运行环境模板发布的权限')
    expect(wrapper.find('input[type="file"]').exists()).toBe(false)
  })

  it('disables publishing cached list data after detail failure and restores actions after retry', async () => {
    const { get, post, wrapper } = mountManager(true, [{
      id: '1f9422a9-713d-4e30-9fad-4132965c32be', name: 'draft', version: 1,
      architectures_json: ['x86_64'], rollout_state: 'draft', vulnerability_state: 'clean',
      verified_at: '2026-10-14T00:00:00Z', rollback_target_id: null,
    }])
    await flushPromises()
    get.mockRejectedValueOnce(new Error('Network Error'))
    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    const action = () => wrapper.findAll('button').find(item => item.text().trim() === '进入灰度')!
    expect(action().attributes('disabled')).toBeDefined()
    expect(post).not.toHaveBeenCalled()
    await wrapper.findAll('button').find(item => item.text().trim() === '重试')!.trigger('click')
    await flushPromises()
    expect(action().attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).not.toContain('无法加载模板详情，当前显示列表中的已知信息')
  })

  it('shows a retryable error instead of treating an invalid list response as empty', async () => {
    const { wrapper } = mountManager(true, null)
    await flushPromises()

    expect(wrapper.text()).toContain('发布列表响应无效，请重试')
    expect(wrapper.text()).not.toContain('尚未登记运行时镜像发布包。')
    expect(wrapper.text()).toContain('重试')
  })

  it('uses the newest verified rollback release when starting a canary', async () => {
    const activeId = '1f9422a9-713d-4e30-9fad-4132965c32be'
    const draftId = 'abf6e16f-d712-4f8d-a566-9339b970ee2a'
    const { post, wrapper } = mountManager(true, [
      {
        id: draftId,
        name: 'code-server',
        version: 8,
        image_digest: 'sha256:' + 'b'.repeat(64),
        architectures_json: ['arm64'],
        rollout_state: 'draft',
        vulnerability_state: 'clean',
        verified_at: '2026-07-17T00:00:00Z',
        rollback_target_id: null,
      },
      {
        id: activeId,
        name: 'code-server',
        version: 7,
        image_digest: 'sha256:' + 'a'.repeat(64),
        architectures_json: ['arm64'],
        rollout_state: 'active',
        vulnerability_state: 'clean',
        verified_at: '2026-07-16T00:00:00Z',
        rollback_target_id: null,
      },
    ])
    await flushPromises()

    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(item => item.text().trim() === '进入灰度')?.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledWith(
      `/api/plugins/training-workspace/runtime-template-releases/${draftId}/transition`,
      {
        target_state: 'canary',
        canary_percent: 100,
        rollback_target_id: activeId,
        block_reason: '',
      },
    )
  })

  it('rejects release metadata with unknown fields', () => {
    expect(parseRuntimeReleaseList({ items: [{
      id: '1f9422a9-713d-4e30-9fad-4132965c32be',
      name: 'code-server',
      version: 7,
      architectures_json: ['x86_64'],
      template_definition_json: {
        lifecycle: 'persistent',
        startup_command: 'code-server',
        health_check_path: '/healthz',
        editor: 'code-server',
        code_repository_integration: true,
        unexpected: true,
      },
      rollout_state: 'active',
      vulnerability_state: 'clean',
      verified_at: null,
      rollback_target_id: null,
    }]})).toBeNull()
  })
})
