import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import CvatConnections from '../../../frontend/CvatConnections.vue'
import CvatConnectionTable from '../../../frontend/components/CvatConnectionTable.vue'

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
}))

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VBottomSheet: {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<section v-if="modelValue"><slot /></section>',
  },
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'loading', 'to'],
    emits: ['click'],
    template: `
      <a v-if="to" v-bind="$attrs" :href="to"><slot /></a>
      <button v-else v-bind="$attrs" type="button" :disabled="disabled || loading" @click="$emit('click')">
        <slot />
      </button>
    `,
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardSubtitle: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VChip: passThrough,
  VCol: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: {
    props: ['items'],
    template: `
      <section>
        <article v-for="item in items" :key="item.id">
          <span>{{ item.name }}</span>
          <slot name="item.actions" :item="item" />
        </article>
      </section>
    `,
  },
  VDialog: { template: '<div><slot /></div>' },
  VDivider: { template: '<hr />' },
  VForm: passThrough,
  VIcon: { template: '<i aria-hidden="true" />' },
  VMenu: { template: '<div><slot name="activator" :props="{}"/><slot/></div>' },
  VList: passThrough,
  VListItemTitle: passThrough,
  VListItem: { props: ['disabled', 'to'], emits: ['click'], template: '<a v-if="to" v-bind="$attrs" :href="to" :aria-disabled="disabled"><slot/></a><button v-else :disabled="disabled" @click="$emit(\'click\')"><slot/></button>' },
  VNavigationDrawer: {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<aside v-if="modelValue"><slot /></aside>',
  },
  VRow: passThrough,
  VSheet: passThrough,
  VSkeletonLoader: { template: '<div aria-label="加载中" />' },
  VSpacer: { template: '<span />' },
  VSelect: {
    props: ['modelValue', 'items'],
    emits: ['update:modelValue'],
    template: '<select><option v-for="item in items" :key="item.value" :value="item.value">{{ item.title }}</option></select>',
  },
  VTextField: {
    inheritAttrs: false,
    props: ['label', 'modelValue'],
    emits: ['update:modelValue'],
    template: '<label><span>{{ label }}</span><input v-bind="$attrs" :aria-label="label" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" /></label>',
  },
}

function mountConnections(
  items: Array<Record<string, unknown>>,
  get = vi.fn(async () => ({ items: items.map(item => ({
    project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', created_by_user_id: 1,
    last_test_status: 'never', last_tested_at: null, last_test_version: '', last_test_template_count: 0,
    last_test_error_code: '', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z', ...item,
  })) })),
  permissions = [
    'plugin.training-cvat.connection.read',
    'plugin.training-cvat.connection.write',
    'plugin.training-cvat.connection.admin',
  ],
  post: ReturnType<typeof vi.fn> = vi.fn(async () => null),
  formValidate: ReturnType<typeof vi.fn> = vi.fn(async () => ({ valid: true })),
  notify: ReturnType<typeof vi.fn> = vi.fn(),
) {
  const wrapper = mount(CvatConnections, {
    props: { projectId: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb' },
    global: {
      provide: {
        httpClient: {
          get,
          post,
        },
        pluginFrontendHost: {
          notify,
          hasPermission: (permission: string | string[]) => Array.isArray(permission)
            ? permission.every(item => permissions.includes(item))
            : permissions.includes(permission),
        },
      },
      stubs: { ...stubs, VForm: { name: 'VForm', emits: ['submit'],
        template: '<form @submit.prevent="$emit(\'submit\', $event)"><slot/></form>',
        methods: { validate: () => formValidate() } } },
    },
  })
  return wrapper
}

describe('CvatConnections', () => {
  it('does not display old health when the authoritative test receipt is unverified', async () => {
    const item = {
      id: '94802e79-a693-4351-9603-b4a8975eaca1', project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb',
      name: '研发CVAT', base_url: 'https://cvat.example.invalid', organization_slug: '',
      enabled: true, token_configured: true, created_by_user_id: 1,
      last_test_status: 'never', last_tested_at: null, last_test_version: '', last_test_template_count: 0,
      last_test_error_code: '', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z',
    }
    const notify = vi.fn()
    const post = vi.fn().mockResolvedValue({ health: { version: 'old-version' }, templates: [], connection: item })
    const wrapper = mountConnections([item], undefined, undefined, post, undefined, notify)
    await flushPromises()
    wrapper.getComponent(CvatConnectionTable).vm.$emit('test', item)
    await flushPromises()
    expect(post).toHaveBeenCalledOnce()
    expect(notify).not.toHaveBeenCalledWith(expect.any(String), 'success')
    expect(notify).toHaveBeenCalledWith('操作失败，请稍后重试', 'error')
    expect(wrapper.text()).not.toContain('old-version')
  })

  it('异步校验开始前锁定，回车和点击并发只验证与提交一次', async () => {
    let resolve!: (value: { valid: boolean }) => void
    const validation = new Promise<{ valid: boolean }>(yes => { resolve = yes })
    const validate = vi.fn().mockReturnValue(validation)
    const post = vi.fn().mockResolvedValue(null)
    const wrapper = mountConnections([], undefined, undefined, post, validate)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '添加连接')!.trigger('click')
    await wrapper.get('form').trigger('submit')
    await wrapper.get('form').trigger('submit')
    expect(validate).toHaveBeenCalledTimes(1)
    expect(post).not.toHaveBeenCalled()
    resolve({ valid: true })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('校验不通过保留敏感输入且不发送请求，随后允许重新校验', async () => {
    const validate = vi.fn().mockResolvedValue({ valid: false })
    const post = vi.fn()
    const wrapper = mountConnections([], undefined, undefined, post, validate)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '添加连接')!.trigger('click')
    await wrapper.get('input[aria-label="CVAT Personal Access Token"]').setValue('disposable-test-input')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.get('input[aria-label="CVAT Personal Access Token"]').element).toHaveProperty('value', 'disposable-test-input')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(validate).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('旧项目保存失败不向新页面发送错误通知', async () => {
    let reject!: (error: unknown) => void
    const pending = new Promise<unknown>((_yes, no) => { reject = no })
    const post = vi.fn().mockReturnValue(pending)
    const notify = vi.fn()
    const wrapper = mountConnections([], undefined, undefined, post, undefined, notify)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '添加连接')!.trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    await wrapper.setProps({ projectId: 'c0d1e2f3-a4b5-4678-9012-abcdef123414' })
    reject(new Error('private late error'))
    await flushPromises()
    expect(notify).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('拒绝只读成员直接发送子组件写事件', async () => {
    const item = {
      id: '94802e79-a693-4351-9603-b4a8975eaca1', project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb',
      name: '研发CVAT', base_url: 'https://cvat.example.invalid', organization_slug: '',
      enabled: true, token_configured: true, created_by_user_id: 1,
      last_test_status: 'never', last_tested_at: null, last_test_version: '', last_test_template_count: 0,
      last_test_error_code: '', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z',
    }
    const post = vi.fn()
    const wrapper = mountConnections([item], undefined, ['plugin.training-cvat.connection.read'], post)
    await flushPromises()
    wrapper.getComponent(CvatConnectionTable).vm.$emit('test', item)
    wrapper.getComponent(CvatConnectionTable).vm.$emit('delete', item)
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('重复测试只发一次，切项目后旧测试结果不污染新目录或再读取', async () => {
    const item = {
      id: '94802e79-a693-4351-9603-b4a8975eaca1', project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb',
      name: '研发CVAT', base_url: 'https://cvat.example.invalid', organization_slug: '',
      enabled: true, token_configured: true, created_by_user_id: 1,
      last_test_status: 'never', last_tested_at: null, last_test_version: '', last_test_template_count: 0,
      last_test_error_code: '', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z',
    }
    let resolve!: (value: unknown) => void
    const pending = new Promise<unknown>(yes => { resolve = yes })
    const post = vi.fn().mockReturnValue(pending)
    const get = vi.fn().mockResolvedValueOnce({ items: [item] }).mockResolvedValueOnce({ items: [] })
    const wrapper = mountConnections([], get, ['plugin.training-cvat.connection.read', 'plugin.training-cvat.connection.write'], post)
    await flushPromises()
    wrapper.getComponent(CvatConnectionTable).vm.$emit('test', item)
    wrapper.getComponent(CvatConnectionTable).vm.$emit('test', item)
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toContain(item.project_id)
    await wrapper.setProps({ projectId: 'c0d1e2f3-a4b5-4678-9012-abcdef123414' })
    resolve({ health: { version: '2.0' }, templates: [], connection: item })
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('第一次使用？按这 3 步完成')
    expect(wrapper.text()).not.toContain('研发CVAT')
    expect(wrapper.find('[aria-label="CVAT 连接详情"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('explains the complete first-run path instead of showing a dead-end empty alert', async () => {
    const wrapper = mountConnections([])

    await flushPromises()

    expect(wrapper.text()).toContain('第一次使用？按这 3 步完成')
    expect(wrapper.text()).toContain('添加连接')
    expect(wrapper.text()).toContain('测试连接')
    expect(wrapper.text()).toContain('导入数据')
    expect(wrapper.text()).toContain('添加第一个 CVAT 连接')
  })

  it('offers a visible import action after a connection has been configured', async () => {
    const wrapper = mountConnections([{
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      name: '研发 CVAT',
      base_url: 'https://cvat.example.test',
      organization_slug: '',
      enabled: true,
      token_configured: true,
    }])

    await flushPromises()

    expect(wrapper.text()).toContain('从此连接导入数据')
    expect(wrapper.get('[data-testid="cvat-start-import-94802e79-a693-4351-9603-b4a8975eaca1"]').attributes('href'))
      .toContain('/imports/new')
  })

  it('does not expose import actions to a connection read-only user', async () => {
    const wrapper = mountConnections([{
      id: '94802e79-a693-4351-9603-b4a8975eaca1',
      name: '研发 CVAT',
      base_url: 'https://cvat.example.test',
      organization_slug: '',
      enabled: true,
      token_configured: true,
    }], undefined, ['plugin.training-cvat.connection.read'])

    await flushPromises()

    expect(wrapper.text()).not.toContain('开始导入')
    expect(wrapper.text()).not.toContain('从此连接导入数据')
    expect(wrapper.find('[data-testid="cvat-start-import-94802e79-a693-4351-9603-b4a8975eaca1"]').exists()).toBe(false)
  })

  it('shows truthful summary filters and opens the connection detail panel', async () => {
    const wrapper = mountConnections([
      {
        id: '94802e79-a693-4351-9603-b4a8975eaca1',
        name: '研发 CVAT',
        base_url: 'https://cvat.example.test',
        organization_slug: 'research',
        enabled: true,
        token_configured: true,
      },
      {
        id: 'c0d1e2f3-a4b5-4678-9012-abcdef123414',
        name: '归档 CVAT',
        base_url: 'https://archive.example.test',
        organization_slug: '',
        enabled: false,
        token_configured: false,
      },
    ])

    await flushPromises()

    expect(wrapper.text()).toContain('总数')
    expect(wrapper.text()).toContain('已连接')
    expect(wrapper.text()).toContain('验证失败')
    expect(wrapper.text()).toContain('已停用')
    expect(wrapper.text()).toContain('搜索连接名称或地址')

    await wrapper.get('.cvat-connections__table .cvat-connection-actions button').trigger('click')
    await flushPromises()

    expect(wrapper.find('[aria-label="CVAT 连接详情"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Token 已配置')
  })

  it('does not turn a missing HTTP response into a false empty state', async () => {
    const wrapper = mountConnections([], vi.fn(async () => null))

    await flushPromises()

    expect(wrapper.text()).toContain('暂时无法读取 CVAT 连接')
    expect(wrapper.text()).not.toContain('第一次使用？按这 3 步完成')
  })
})
