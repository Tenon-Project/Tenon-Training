import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import { createVuetify } from 'vuetify'
import { describe, expect, it, vi } from 'vitest'
import WorkspaceManager from '../../frontend/WorkspaceManager.vue'
import WorkspacePolicyDialog from '../../frontend/components/WorkspacePolicyDialog.vue'
import WorkspaceSessionTable from '../../frontend/components/WorkspaceSessionTable.vue'
import zhCNMessages from '../../frontend/i18n/zh-CN.json'

const i18n = createI18n({
  legacy: false,
  locale: 'zh-CN',
  fallbackLocale: 'zh-CN',
  messages: { 'zh-CN': zhCNMessages },
})

const passThrough = { template: '<div><slot /></div>' }

// VDataTable stub：渲染表头与行插槽，供测试断言列与单元格内容。
const VDataTable = defineComponent({
  name: 'VDataTable',
  props: ['items', 'headers', 'loading', 'search', 'itemsPerPageOptions'],
  emits: ['update:search'],
  setup(props, { slots }) {
    return () => {
      const headers = (props.headers as Array<{ key: string; title: string }>) || []
      const items = (props.items as Array<Record<string, unknown>>) || []
      const body = items.length
        ? items.map((item) => h('tr', { key: String(item.id), 'data-row-id': String(item.id) },
          headers.map(header => h('td', { key: header.key, 'data-cell': header.key },
            slots[`item.${header.key}`]?.({ item, headers })))))
        : [h('tr', { 'data-row-id': 'no-data' }, [slots['no-data']?.({ items: [] })])]
      return h('div', { 'data-testid': 'v-data-table' }, [
        h('thead', headers.map(header => h('th', { key: header.key, 'data-header': header.key }, header.title))),
        h('tbody', body),
      ])
    }
  },
})

const VMenu = defineComponent({
  name: 'VMenu',
  setup(_, { slots }) {
    return () => h('div', { 'data-testid': 'v-menu' }, [
      h('div', { 'data-testid': 'menu-activator' }, slots.activator?.({ props: { onClick: () => undefined } })),
      h('div', { 'data-testid': 'menu-content' }, slots.default?.()),
    ])
  },
})

const VSelect = defineComponent({
  name: 'VSelect',
  props: ['items', 'label', 'modelValue'],
  emits: ['update:modelValue'],
  setup(props, { attrs, emit }) {
    return () => h('div', { class: 'stub-select', 'data-label': props.label }, [
      h('select', {
        value: props.modelValue ?? '',
        'aria-label': attrs['aria-label'],
        onChange: (event: Event) => emit('update:modelValue', (event.target as HTMLSelectElement).value),
      }, ((props.items as Array<{ value: string; title: string }>) || []).map(item =>
        h('option', { key: item.value, value: item.value }, item.title))),
    ])
  },
})

const VTextField = defineComponent({
  name: 'VTextField',
  props: ['modelValue', 'placeholder', 'type', 'error', 'errorMessages'],
  emits: ['update:modelValue'],
  setup(props, { attrs, emit }) {
    return () => h('div', { class: 'stub-text-field' }, [
      h('input', {
        value: props.modelValue ?? '',
        type: props.type ?? 'text',
        placeholder: (props.placeholder as string | undefined) ?? attrs.placeholder,
        'aria-label': attrs['aria-label'],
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
  props: ['modelValue', 'placeholder', 'error', 'errorMessages'],
  emits: ['update:modelValue'],
  setup(props, { attrs, emit }) {
    return () => h('div', { class: 'stub-textarea' }, [
      h('textarea', {
        value: props.modelValue ?? '',
        placeholder: (props.placeholder as string | undefined) ?? attrs.placeholder,
        onInput: (event: Event) => emit('update:modelValue', (event.target as HTMLTextAreaElement).value),
      }),
      props.error && props.errorMessages
        ? h('div', { class: 'stub-field-error' }, String(props.errorMessages))
        : null,
    ])
  },
})

const stubs = {
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VAvatar: passThrough,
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
  VChip: passThrough,
  VCol: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VForm: {
    emits: ['submit'],
    methods: {
      validate: async () => ({ valid: true }),
    },
    template: '<form v-bind="$attrs" @submit.prevent="$emit(\'submit\', $event)"><slot /></form>',
  },
  VIcon: passThrough,
  VList: passThrough,
  VListItem: {
    props: ['disabled'],
    template: '<button type="button" :disabled="disabled" class="stub-list-item"><slot /></button>',
  },
  VListItemTitle: passThrough,
  VMenu,
  VProgressLinear: passThrough,
  VNavigationDrawer: {
    props: ['modelValue'],
    template: '<aside v-if="modelValue"><slot /></aside>',
  },
  VRow: passThrough,
  VDataTable,
  VSelect,
  VSkeletonLoader: { template: '<div aria-label="正在加载编辑会话" />' },
  VSpacer: passThrough,
  VTable: passThrough,
  VTextField,
  VTextarea,
  WorkspaceStopConfirmDialog: {
    props: ['modelValue', 'workspace', 'loading', 'forced'],
    emits: ['update:modelValue', 'confirm'],
    template: '<div v-if="modelValue" data-testid="stop-confirm-dialog"><span>不可恢复</span><span>终端进程</span><button data-testid="confirm-stop" @click="$emit(\'confirm\')">确认停止</button><button data-testid="cancel-stop" @click="$emit(\'update:modelValue\', false)">取消</button></div>',
  },
}

const projectA = { id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', name: '图像分类平台' }
const projectB = { id: 'b7e6a5f4-0c1d-4e2f-9a3b-5c6d7e8f9a0b', name: '目标检测平台' }
const templateVersion = {
  id: 'a9d410ae-060d-4a77-9163-f0cf15cb3655',
  name: 'code-server',
  version: 3,
  architectures: ['x86_64'],
  rollout_state: 'active',
}

function makeWorkspace(overrides: Record<string, unknown> = {}) {
  return {
    id: '76805f10-386a-46b1-b94e-eddf28a813b4',
    project_id: projectA.id,
    name: 'liuying-vision-lab',
    state: 'stopped',
    desired_state: 'stopped',
    runtime_pool_id: '2ce19b4b-8a20-4b93-ae9e-20457f88456b',
    runtime_template_version_id: templateVersion.id,
    resource_class: 'standard-2c4g',
    can_resize: true,
    version: 4,
    owner_user_id: 12,
    owner_name: '刘颖',
    owner_email: 'liu.ying@corp.example',
    idle_timeout_seconds: 1800,
    max_runtime_seconds: 43200,
    last_activity_at: null,
    last_started_at: null,
    idle_deadline: null,
    max_run_deadline: null,
    storage_logical_bytes: 0,
    storage_physical_bytes: 0,
    storage_inodes: 0,
    storage_usage_generation: 0,
    storage_measured_at: null,
    storage_status: 'unknown',
    storage_freshness: 'unknown',
    disk_quota_bytes: 20 * 1024 ** 3,
    disk_quota_inodes: 100_000,
    dirty_state: 'unknown',
    unsaved_file_count: 0,
    git_change_count: 0,
    active_terminal_count: 0,
    active_task_count: 0,
    debug_active: false,
    runtime_status_at: null,
    updated_at: '2026-08-20T08:30:00Z',
    ...overrides,
  }
}

function makeAdminCatalog() {
  return {
    projects: [projectA, projectB],
    templates: [templateVersion],
    runtime_pools: [],
    items: [
      {
        ...makeWorkspace(),
        project_id: projectA.id,
        project_name: projectA.name,
      },
      {
        ...makeWorkspace({
          id: '0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a',
          name: 'wang-chen-det',
          state: 'running',
          desired_state: 'running',
          owner_user_id: 15,
          owner_name: '王晨',
          owner_email: 'wang.chen@corp.example',
          idle_timeout_seconds: 3600,
          max_runtime_seconds: 72000,
          updated_at: '2026-08-20T09:00:00Z',
        }),
        project_id: projectA.id,
        project_name: projectA.name,
      },
      {
        ...makeWorkspace({
          id: '1e2f3a4b-5c6d-4e7f-8a9b-0c1d2e3f4a5b',
          name: 'chen-jj-seg',
          project_id: projectB.id,
          state: 'idle',
          desired_state: 'running',
          owner_user_id: 9,
          owner_name: '陈俊杰',
          owner_email: 'chen.jj@corp.example',
          updated_at: '2026-08-19T22:10:00Z',
        }),
        project_id: projectB.id,
        project_name: projectB.name,
      },
    ],
  }
}

function defaultGet() {
  return vi.fn(async (url: string) => {
    if (url.endsWith('/admin/workspaces')) return makeAdminCatalog()
    if (url.endsWith('/projects')) return { items: [projectA, projectB] }
    if (url.includes('/diagnostics')) {
      return {
        workspace: makeWorkspace({ last_activity_at: '2026-08-20T09:30:00Z' }),
        runtime: {
          pool_name: '验收运行池',
          target_kind: 'local',
          binding_state: 'unbound',
          placement_available: false,
          synced_at: null,
        },
        traffic: {
          workspace_id: '76805f10-386a-46b1-b94e-eddf28a813b4',
          window_count: 1,
          ingress_bytes: 1024,
          egress_bytes: 2048,
          peak_connections: 2,
          active_milliseconds: 60000,
          rate_limit_events: 0,
          backpressure_milliseconds: 0,
          abnormal_disconnects: 0,
        },
        latest_operation: null,
      }
    }
    if (url.includes('/runtime-templates')) return { items: [templateVersion] }
    const detail = makeAdminCatalog().items.find(row => url.endsWith(`/projects/${row.project_id}/workspaces/${row.id}`))
    if (detail) return detail
    if (url.includes('/workspaces')) {
      if (url.includes(`/projects/${projectA.id}/`)) {
        return { items: [
          makeWorkspace(),
          makeWorkspace({
            id: '0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a',
            name: 'wang-chen-det',
            state: 'running',
            desired_state: 'running',
            owner_user_id: 15,
            owner_name: '王晨',
            owner_email: 'wang.chen@corp.example',
            idle_timeout_seconds: 3600,
            max_runtime_seconds: 72000,
            updated_at: '2026-08-20T09:00:00Z',
          }),
        ] }
      }
      if (url.includes(`/projects/${projectB.id}/`)) {
        return { items: [
          makeWorkspace({
            id: '1e2f3a4b-5c6d-4e7f-8a9b-0c1d2e3f4a5b',
            name: 'chen-jj-seg',
            state: 'idle',
            desired_state: 'running',
            owner_user_id: 9,
            owner_name: '陈俊杰',
            owner_email: 'chen.jj@corp.example',
            updated_at: '2026-08-19T22:10:00Z',
          }),
        ] }
      }
    }
    return { items: [] }
  })
}

function mountManager(options: {
  permission?: boolean
  get?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
  notify?: ReturnType<typeof vi.fn>
} = {}) {
  const notify = options.notify || vi.fn()
  const get = options.get || defaultGet()
  const post = options.post || vi.fn(async () => ({ workspace: makeWorkspace() }))
  const wrapper = mount(WorkspaceManager, {
    global: {
      provide: {
        httpClient: { get, post },
        pluginSDK: { i18n: (key: string, params?: Record<string, string | number>) => i18n.global.t(key, params || {}) },
        pluginFrontendHost: {
          notify,
          hasPermission: () => options.permission !== false,
        },
      },
      plugins: [createVuetify({ display: { mobileBreakpoint: 'sm' } }), i18n],
      stubs,
    },
  })
  return { get, notify, post, wrapper }
}

async function switchToTableView(
  wrapper: ReturnType<typeof mountManager>['wrapper'],
  post?: ReturnType<typeof vi.fn>,
) {
  const tableBtn = wrapper.findAll('.workspace-manager__view-btn').find(btn => btn.text().includes('列表视图'))
  if (tableBtn) {
    await tableBtn.trigger('click')
    await flushPromises()
  }
  post?.mockClear()
}

function rowFor(wrapper: ReturnType<typeof mountManager>['wrapper'], workspaceId: string) {
  return wrapper.find(`tr[data-row-id="${workspaceId}"]`)
}

describe('WorkspaceManager（系统级跨项目表格）', () => {
  it('跨项目聚合会话行并展示 8 列表头', async () => {
    const { wrapper } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)

    const headers = wrapper.findAll('[data-header]').map(node => node.text())
    expect(headers).toEqual(['用户', '项目', '编辑器', '状态', '最近活动', '运行时', '节点 / 运行池', '操作'])
    const rows = wrapper.findAll('tr[data-row-id]')
    expect(rows.length).toBe(3)
    // 用户列：姓名 + 邮箱
    const firstRow = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
    expect(firstRow.text()).toContain('刘颖')
    expect(firstRow.text()).toContain('liu.ying@corp.example')
    // 项目列：跨项目名称
    expect(firstRow.text()).toContain('图像分类平台')
    expect(rowFor(wrapper, '1e2f3a4b-5c6d-4e7f-8a9b-0c1d2e3f4a5b').text()).toContain('目标检测平台')
    // 编辑器列由真实 Runtime 模板名称驱动
    expect(firstRow.text()).toContain('code-server v3')
  })

  it('按状态筛选只保留匹配行', async () => {
    const { wrapper } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)

    const select = wrapper.find('select[aria-label="按状态筛选编辑会话"]')
    await select.setValue('running')
    await flushPromises()

    const rows = wrapper.findAll('tr[data-row-id]')
    expect(rows.length).toBe(1)
    expect(rows[0].attributes('data-row-id')).toBe('0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a')
  })

  it('项目、用户、状态与最近活动筛选器渲染真实 aria 文案', async () => {
    const { wrapper } = mountManager()
    await flushPromises()

    expect(wrapper.find('select[aria-label="按训练项目筛选"]').exists()).toBe(true)
    expect(wrapper.find('select[aria-label="按用户筛选"]').exists()).toBe(true)
    expect(wrapper.find('select[aria-label="按状态筛选编辑会话"]').exists()).toBe(true)
    expect(wrapper.find('input[aria-label="搜索编辑会话"]').exists()).toBe(true)
  })

  it('只读管理员不可见任何写操作菜单项', async () => {
    const { wrapper } = mountManager({ permission: false })
    await flushPromises()

    const menuText = wrapper.findAll('[data-testid="menu-content"]').map(node => node.text()).join('|')
    expect(menuText).not.toContain('启动')
    expect(menuText).not.toContain('终止会话')
    expect(menuText).not.toContain('调整策略')
    expect(menuText).not.toContain('调整存储')
    expect(menuText).not.toContain('回收会话')
    // 只读诊断入口保留
    expect(menuText).toContain('运行状态')
    expect(menuText).toContain('流量')
    expect(menuText).toContain('记录')
  })

  it('只读身份的伪造表格写事件不能发出请求', async () => {
    const post = vi.fn(async () => ({ workspace: makeWorkspace() }))
    const { wrapper } = mountManager({ permission: false, post })
    await flushPromises()
    await switchToTableView(wrapper, post)
    const table = wrapper.findComponent(WorkspaceSessionTable)
    for (const action of ['start', 'stop', 'delete', 'policy', 'resize']) table.vm.$emit('action', action, makeWorkspace())
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.find('textarea').exists()).toBe(false)
    wrapper.unmount()
  })

  it('全局环境管理会话不显示也不执行旧单会话资源及策略变更', async () => {
    const catalog = makeAdminCatalog()
    catalog.items[0] = { ...catalog.items[0], environment_managed: true, can_resize: false } as typeof catalog.items[0]
    const get = vi.fn(async () => catalog)
    const post = vi.fn(async () => ({workspace: makeWorkspace()}))
    const { wrapper } = mountManager({ get, post })
    await flushPromises()
    await switchToTableView(wrapper, post)
    const row = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
    expect(row.text()).toContain('由全局环境设置管理')
    const menu = row.find('[data-testid="menu-content"]').text()
    expect(menu).not.toContain('调整策略')
    expect(menu).not.toContain('调整存储')
    const table = wrapper.findComponent(WorkspaceSessionTable)
    table.vm.$emit('action', 'policy', makeWorkspace())
    table.vm.$emit('action', 'resize', makeWorkspace())
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.find('textarea').exists()).toBe(false)
    wrapper.unmount()
  })

  it('管理员菜单项按状态机条件显示', async () => {
    const { wrapper } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)

    // stopped：可启动、可回收；不可终止
    const stoppedMenu = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .find('[data-testid="menu-content"]').text()
    expect(stoppedMenu).toContain('启动')
    expect(stoppedMenu).toContain('调整策略')
    expect(stoppedMenu).toContain('调整存储')
    expect(stoppedMenu).not.toContain('回收编辑会话')
    expect(rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4').find('[aria-label="回收编辑会话"]').exists()).toBe(true)
    expect(stoppedMenu).not.toContain('终止会话')

    // running：可终止；不可启动/回收
    const runningMenu = rowFor(wrapper, '0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a')
      .find('[data-testid="menu-content"]').text()
    expect(runningMenu).toContain('终止会话')
    expect(runningMenu).not.toContain('启动')
    expect(runningMenu).not.toContain('回收会话')
  })

  it('启动后刷新不会被先前在途的列表请求吞掉', async () => {
    const { wrapper, get } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)
    let resolve!: (value: unknown) => void
    get.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const table = wrapper.findComponent(WorkspaceSessionTable)
    table.vm.$emit('refresh')
    await flushPromises()
    const before = get.mock.calls.length
    const start = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '启动')
    await start!.trigger('click')
    await flushPromises()
    expect(get.mock.calls.length).toBeGreaterThan(before)
    resolve({ items: [] })
    await flushPromises()
    expect(wrapper.text()).toContain('liuying-vision-lab')
    wrapper.unmount()
  })

  it('从菜单提交带版本号与幂等键的启动操作', async () => {
    const post = vi.fn(async () => ({ workspace: makeWorkspace() }))
    const { wrapper } = mountManager({ post })
    await flushPromises()
    await switchToTableView(wrapper, post)

    const start = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '启动')
    expect(start).toBeDefined()
    await start!.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    const [url, payload] = post.mock.calls[0]
    expect(url).toBe('/api/plugins/training-workspace/projects/90fd3c0f-a3cb-41da-b07c-25e0e06629bb/workspaces/76805f10-386a-46b1-b94e-eddf28a813b4/start')
    expect(payload).toMatchObject({ expected_version: 4 })
    expect(typeof payload.operation_id).toBe('string')
    expect(payload.idempotency_key).toMatch(/^workspace-start:76805f10-386a-46b1-b94e-eddf28a813b4:4:/)
  })

  it('终止会话先 GET 最新详情和意图票据，再弹出确认并提交精确版本', async () => {
    const workspace = makeAdminCatalog().items[1]
    const token = 'a'.repeat(43)
    const post = vi.fn(async () => ({ workspace: makeWorkspace() }))
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => url.endsWith(`/workspaces/${workspace.id}`)
      ? { ...workspace, version: 17, stop_intent: { workspace_version: 17, token } }
      : baseGet(url))
    const { wrapper } = mountManager({ get, post })
    await flushPromises()
    await switchToTableView(wrapper, post)

    const stop = rowFor(wrapper, workspace.id).findAll('button').find(button => button.text().trim() === '终止会话')
    await stop!.trigger('click')
    await flushPromises()
    expect(get.mock.calls.at(-1)?.[0]).toMatch(new RegExp(`/projects/${workspace.project_id}/workspaces/${workspace.id}$`))
    expect(wrapper.get('[data-testid="stop-confirm-dialog"]').exists()).toBe(true)
    expect(post).not.toHaveBeenCalled()

    await wrapper.get('[data-testid="confirm-stop"]').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    const [url, payload] = post.mock.calls[0]
    expect(url).toMatch(new RegExp(`/workspaces/${workspace.id}/stop$`))
    expect(payload).toMatchObject({ expected_version: 17, stop_intent: token })
  })

  it('停止意图失效后只重新确认，不自动重试旧请求或使用新票据跳过确认', async () => {
    const workspace = makeAdminCatalog().items[1]
    const baseGet = defaultGet()
    let detailReads = 0
    const get = vi.fn(async (url: string) => {
      if (!url.endsWith(`/workspaces/${workspace.id}`)) return baseGet(url)
      detailReads++
      const version = 16 + detailReads
      return { ...workspace, version, stop_intent: { workspace_version: version, token: (detailReads === 1 ? 'a' : 'b').repeat(43) } }
    })
    let stopPosts = 0
    const post = vi.fn(async (url: string) => {
      if (url.endsWith('/telemetry-stream/ticket')) return {}
      stopPosts += 1
      if (stopPosts === 1) throw { response: { status: 409, data: { code: 'training_workspace.stop_intent_stale', message: 'workspace version differs' } } }
      return { workspace: makeWorkspace() }
    })
    const { wrapper } = mountManager({ get, post })
    await flushPromises()
    await switchToTableView(wrapper, post)
    await rowFor(wrapper, workspace.id).findAll('button').find(button => button.text().trim() === '终止会话')!.trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="confirm-stop"]').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('工作区状态已更新，请重新确认停止')
    expect(wrapper.find('[data-testid="stop-confirm-dialog"]').exists()).toBe(false)
    await wrapper.findAll('button').find(button => button.text().trim() === '重新确认')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="stop-confirm-dialog"]').exists()).toBe(true)
    expect(post).toHaveBeenCalledTimes(1)
    await wrapper.get('[data-testid="confirm-stop"]').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[1][1]).toMatchObject({expected_version:18,stop_intent:'b'.repeat(43)})
  })

  it.each([
    ['owner', {owner_user_id:999}],
    ['project', {project_id:projectB.id}],
    ['no longer running', {state:'stopped',desired_state:'stopped'}],
    ['invalid ticket', {stop_intent:{workspace_version:999,token:'a'.repeat(43)}}],
  ])('安全确认拒绝变更/伪造目标：%s', async (_, change) => {
    const workspace = makeAdminCatalog().items[1]
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => url.endsWith(`/workspaces/${workspace.id}`)
      ? {...workspace,version:17,...change}
      : baseGet(url))
    const { wrapper, post } = mountManager({ get })
    await flushPromises()
    await switchToTableView(wrapper, post)
    await rowFor(wrapper, workspace.id).findAll('button').find(button => button.text().trim() === '终止会话')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('无法确认当前工作区状态')
    expect(wrapper.find('[data-testid="stop-confirm-dialog"]').exists()).toBe(false)
    expect(post).not.toHaveBeenCalled()
  })

  it('从 code-server 深链打开终止确认并清除查询参数', async () => {
    window.history.replaceState({}, '', '/?workspace=0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a&action=stop')
    const { wrapper } = mountManager()
    await flushPromises()

    expect(wrapper.get('[data-testid="stop-confirm-dialog"]').exists()).toBe(true)
    expect(window.location.search).toBe('')
  })

  it('failed+desired=stopped 只保留停止重试', async () => {
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/admin/workspaces')) {
        return {
          ...makeAdminCatalog(),
          projects: [projectA],
          items: [{
            ...makeWorkspace({ state: 'failed', desired_state: 'stopped' }),
            project_id: projectA.id,
            project_name: projectA.name,
          }],
        }
      }
      if (url.endsWith('/projects')) return { items: [projectA] }
      if (url.includes('/runtime-templates')) return { items: [templateVersion] }
      if (url.includes('/workspaces')) return { items: [makeWorkspace({ state: 'failed', desired_state: 'stopped' })] }
      return baseGet(url)
    })
    const { wrapper } = mountManager({ get })
    await flushPromises()
    await switchToTableView(wrapper)

    const menu = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .find('[data-testid="menu-content"]').text()
    expect(menu).toContain('终止会话')
    expect(menu).not.toContain('启动')
  })

  it('提交策略调整：payload 含分钟值、幂等键与原因，成功后通知并刷新', async () => {
    const post = vi.fn(async () => ({ workspace: makeWorkspace() }))
    const notify = vi.fn()
    const { wrapper } = mountManager({ post, notify })
    await flushPromises()
    await switchToTableView(wrapper, post)

    const policyItem = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '调整策略')
    await policyItem!.trigger('click')
    await flushPromises()

    // M21 弹窗打开：会话信息与策略配置
    expect(wrapper.text()).toContain('调整会话运行策略')
    expect(wrapper.text()).toContain('刘颖')
    expect(wrapper.text()).toContain('图像分类平台')

    // 修改空闲超时为 90 分钟
    const idleField = wrapper.find('.policy-dialog__number-field input')
    await idleField.setValue('90')
    // 填写原因
    const reasonField = wrapper.find('textarea')
    await reasonField.setValue('验证策略调整链路，原因长度超过十个字。')

    const confirm = wrapper.findAll('button').find(button => button.text().trim() === '应用策略调整')
    await confirm!.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    const [url, payload] = post.mock.calls[0]
    expect(url).toBe('/api/plugins/training-workspace/projects/90fd3c0f-a3cb-41da-b07c-25e0e06629bb/workspaces/76805f10-386a-46b1-b94e-eddf28a813b4/policy')
    expect(payload).toMatchObject({
      expected_version: 4,
      idle_timeout_minutes: 90,
      max_runtime_minutes: 720,
      reason: '验证策略调整链路，原因长度超过十个字。',
    })
    expect(payload.idempotency_key).toMatch(/^workspace-policy:76805f10-386a-46b1-b94e-eddf28a813b4:4:/)
    expect(notify).toHaveBeenCalledWith('运行策略已更新', 'success')
  })

  it('策略请求在途时拒绝重复提交事件', async () => {
    let finish: (() => void) | undefined
    const post = vi.fn(() => new Promise(resolve => {
      finish = () => resolve({ workspace: makeWorkspace() })
    }))
    const { wrapper } = mountManager({ post })
    await flushPromises()
    await switchToTableView(wrapper, post)
    const item = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '调整策略')
    await item!.trigger('click')
    const dialog = wrapper.findComponent(WorkspacePolicyDialog)
    const request = { idleTimeoutMinutes: 90, maxRuntimeMinutes: 720, reason: '验证策略在途重复提交保护。' }
    dialog.vm.$emit('submit', request)
    dialog.vm.$emit('submit', request)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    finish!()
    await flushPromises()
    wrapper.unmount()
  })

  it.each([
    [409, '会话信息已更新，请取消后刷新列表再调整。'],
    [403, '没有调整此会话策略的权限。'],
    [404, '会话不存在或已被移除，请刷新列表。'],
    [503, '策略调整未完成，请重试。'],
  ])('策略写入失败%s显示本地化提示并保留草稿', async (status, message) => {
    const post = vi.fn(async () => {
      throw { response: { status, data: { message: 'workspace version differs private-backend-detail' } } }
    })
    const { wrapper, notify } = mountManager({ post })
    await flushPromises()
    await switchToTableView(wrapper)
    const item = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '调整策略')
    await item!.trigger('click')
    await wrapper.find('.policy-dialog__number-field input').setValue('90')
    await wrapper.find('textarea').setValue('训练数据准备需要增加连续编辑时间。')
    const confirm = wrapper.findAll('button').find(button => button.text().trim() === '应用策略调整')!
    await confirm.trigger('click')
    await flushPromises()
    expect(wrapper.findComponent(WorkspacePolicyDialog).text()).toContain(message)
    expect(wrapper.text()).not.toContain('private-backend-detail')
    expect(wrapper.find('.policy-dialog__number-field input').element).toHaveValue(90)
    expect(wrapper.find('textarea').element).toHaveValue('训练数据准备需要增加连续编辑时间。')
    expect(confirm.attributes('disabled')).toBeUndefined()
    expect(notify).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('刷新后移除的项目筛选回退到全部项目', async () => {
    let catalog = makeAdminCatalog()
    const baseGet = defaultGet()
    const get = vi.fn((url: string) => url.endsWith('/admin/workspaces') ? Promise.resolve(catalog) : baseGet(url))
    const { wrapper } = mountManager({ get })
    await flushPromises()
    const select = wrapper.findAll('select')[0]
    await select.setValue(projectA.id)
    catalog = { ...catalog, projects: [projectB], items: catalog.items.filter(item => item.project_id === projectB.id) }
    const refresh = wrapper.findAll('button').find(button => button.text().trim() === '刷新')!
    await refresh.trigger('click')
    await flushPromises()
    expect(select.element).toHaveValue('all')
    expect(wrapper.text()).not.toContain(projectA.id)
    wrapper.unmount()
  })

  it('首次加载展示骨架屏', async () => {
    const get = vi.fn(() => new Promise(() => undefined))
    const { wrapper } = mountManager({ get })
    await flushPromises()

    expect(wrapper.get('[role="status"][aria-busy="true"]').exists()).toBe(true)
    expect(wrapper.findAll('.tenon-skeleton-block').length).toBeGreaterThan(0)
  })

  it('空数据展示空态提示', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/admin/workspaces')) return { projects: [], templates: [], runtime_pools: [], items: [] }
      if (url.endsWith('/projects')) return { items: [] }
      return { items: [] }
    })
    const { wrapper } = mountManager({ get })
    await flushPromises()

    expect(wrapper.text()).toContain('还没有私有编辑会话。')
  })

  it('列表加载失败展示可重试的结构化错误', async () => {
    const notify = vi.fn()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/admin/workspaces')) throw { response: { data: { message: 'Workspace 服务暂不可用' } } }
      return { items: [] }
    })
    const { wrapper } = mountManager({ get, notify })
    await flushPromises()

    expect(wrapper.text()).toContain('无法加载编辑会话，请重试')
    expect(wrapper.text()).toContain('重试')
    expect(notify).toHaveBeenCalledWith('无法加载编辑会话，请重试', 'error')
  })

  it('运行操作服务失败时保留页面内错误并可从当前会话版本重试', async () => {
    let attempts = 0
    const post = vi.fn(async (url: string) => {
      if (url.endsWith('/telemetry-stream/ticket')) return {}
      attempts += 1
      if (attempts === 1) throw { response: { data: { message: 'Runtime 服务暂不可用' } } }
      return { workspace: makeWorkspace({ state: 'starting', desired_state: 'running', version: 5 }) }
    })
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => {
      const response = await baseGet(url)
      if (attempts > 0 && url.endsWith('/admin/workspaces')) {
        return {
          ...response,
          items: response.items.map((item: SessionRow) => ({ ...item, version: 5 })),
        }
      }
      return response
    })
    const { wrapper } = mountManager({ post, get })
    await flushPromises()
    await switchToTableView(wrapper, post)

    const start = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '启动')
    await start!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('Runtime 服务暂不可用')
    const retry = wrapper.findAll('button').find(button => button.text().trim() === '重试')
    expect(retry).toBeDefined()

    await retry!.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[1][1]).toMatchObject({ expected_version: 5 })
    expect(wrapper.text()).not.toContain('Runtime 服务暂不可用')
  })

  it('运行状态弹窗展示真实运行时事实', async () => {
    const { wrapper } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)

    // stopped 会话才展示“恢复后保留”说明
    const runtimeItem = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '运行状态')
    await runtimeItem!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('恢复后保留')
    expect(wrapper.text()).toContain('终端、调试会话和后台任务不会恢复')
  })

  it('查看诊断调用真实 diagnostics API 并展示已采集事实', async () => {
    const { wrapper, get } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)

    const diagnosticsButton = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button')
      .find(button => button.attributes('aria-label') === '查看诊断')
    expect(diagnosticsButton).toBeDefined()

    await diagnosticsButton!.trigger('click')
    await flushPromises()

    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/projects/90fd3c0f-a3cb-41da-b07c-25e0e06629bb/workspaces/76805f10-386a-46b1-b94e-eddf28a813b4/diagnostics', expect.objectContaining({ signal: expect.any(AbortSignal) }))
    expect(wrapper.text()).toContain('编辑会话访问诊断')
    expect(wrapper.text()).toContain('验收运行池')
    expect(wrapper.text()).toContain('1 KiB')
  })

  it('操作记录展示策略调整原因', async () => {
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/operations')) {
        return { items: [{
          id: '1636b628-9b75-4dbd-a4ec-24f42cc385af',
          workspace_id: '76805f10-386a-46b1-b94e-eddf28a813b4',
          actor_user_id: 1,
          kind: 'policy_update',
          state: 'succeeded',
          attempts: 0,
          error_code: '',
          error_message: '',
          result: { idle_timeout_seconds: 5400, max_runtime_seconds: 86400, reason: '延长空闲超时以支持长时实验' },
          started_at: '2026-08-20T08:00:00Z',
          completed_at: '2026-08-20T08:00:00Z',
          created_at: '2026-08-20T08:00:00Z',
          updated_at: '2026-08-20T08:00:00Z',
        }] }
      }
      return baseGet(url)
    })
    const { wrapper } = mountManager({ get })
    await flushPromises()
    await switchToTableView(wrapper)

    const opsItem = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '记录')
    await opsItem!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('调整策略')
    expect(wrapper.text()).toContain('调整原因：延长空闲超时以支持长时实验')
  })

  it('操作失败只展示本地化摘要，不泄露运行时内部错误详情', async () => {
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/operations')) {
        return { items: [{
          id: '9ed0771e-3bf0-4a25-8d8c-ea3373423b55',
          workspace_id: '76805f10-386a-46b1-b94e-eddf28a813b4',
          actor_user_id: 1,
          kind: 'stop',
          state: 'failed',
          attempts: 2,
          error_code: 'workspace_worker_retry_exhausted',
          error_message: '插件 training-workspace 执行错误: Workspace Runtime lease is inactive',
          result: {},
          started_at: '2026-08-20T08:00:00Z',
          completed_at: '2026-08-20T08:00:00Z',
          created_at: '2026-08-20T08:00:00Z',
          updated_at: '2026-08-20T08:00:00Z',
        }] }
      }
      return baseGet(url)
    })
    const { wrapper } = mountManager({ get })
    await flushPromises()
    await switchToTableView(wrapper)

    const opsItem = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
      .findAll('button').find(button => button.text().trim() === '记录')
    await opsItem!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('运行时暂时不可用，操作未完成。请检查运行池后重试。')
    expect(wrapper.text()).not.toContain('workspace_worker_retry_exhausted')
    expect(wrapper.text()).not.toContain('Workspace Runtime lease is inactive')
  })

  it('状态概览快筛栏可一键切换状态筛选并还原', async () => {
    const { wrapper } = mountManager()
    await flushPromises()
    await switchToTableView(wrapper)

    const runningPill = wrapper.findAll('.workspace-manager__stat-pill').find(node => node.text().includes('运行中'))
    expect(runningPill).toBeDefined()
    await runningPill!.trigger('click')
    await flushPromises()

    expect(wrapper.findAll('tr[data-row-id]').length).toBe(1)
    expect(wrapper.findAll('tr[data-row-id]')[0].attributes('data-row-id')).toBe('0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a')

    // 再次点击同一状态胶囊，清除筛选
    await runningPill!.trigger('click')
    await flushPromises()
    expect(wrapper.findAll('tr[data-row-id]').length).toBe(3)
  })

  it('将内部 UUID 格式的全局环境模板名映射为可读中文名称', async () => {
    const baseCatalog = makeAdminCatalog()
    const uuidTemplate = {
      ...templateVersion,
      id: '33333333-4444-4555-8666-777777777777',
      name: 'environment-de298e64-6609-4536-9e3f-1234567890ab',
      version: 2,
    }
    const catalog = {
      ...baseCatalog,
      templates: [templateVersion, uuidTemplate],
      items: [
        {
          ...baseCatalog.items[0],
          runtime_template_version_id: uuidTemplate.id,
          environment_managed: true,
        },
      ],
    }
    const get = vi.fn(async () => catalog)
    const { wrapper } = mountManager({ get })
    await flushPromises()
    await switchToTableView(wrapper)

    const row = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4')
    expect(row.text()).toContain('全局环境 v2')
    expect(row.text()).not.toContain('environment-de298e64')
  })

  it('点击操作失败状态标签直接打开诊断弹窗', async () => {
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/admin/workspaces')) {
        return {
          ...makeAdminCatalog(),
          items: [{
            ...makeWorkspace({ state: 'failed', desired_state: 'running' }),
            project_id: projectA.id,
            project_name: projectA.name,
          }],
        }
      }
      return baseGet(url)
    })
    const { wrapper } = mountManager({ get })
    await flushPromises()
    await switchToTableView(wrapper)

    const chip = rowFor(wrapper, '76805f10-386a-46b1-b94e-eddf28a813b4').find('.workspace-manager__state-chip')
    await chip.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('编辑会话访问诊断')
  })

  it('列表视图勾选行后展示批量操作栏并支持批量启动', async () => {
    const post = vi.fn(async () => ({ workspace: makeWorkspace() }))
    const { wrapper } = mountManager({ post })
    await flushPromises()
    await switchToTableView(wrapper, post)

    const table = wrapper.findComponent(WorkspaceSessionTable)
    table.vm.$emit('update:selectedIds', ['76805f10-386a-46b1-b94e-eddf28a813b4'])
    await flushPromises()

    expect(wrapper.text()).toContain('已选 1 项')
    const batchStartBtn = wrapper.findAll('button').find(button => button.text().includes('批量启动'))
    expect(batchStartBtn).toBeDefined()
    await batchStartBtn!.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toContain('/76805f10-386a-46b1-b94e-eddf28a813b4/start')
  })

  it('卡片分隔环境与运行池，隐藏内部私有会话名但保留完整名称供查看', async () => {
    const catalog = makeAdminCatalog()
    const names = [
      'private-editor-12-v2-uBRYwFcCXmWh2yBeKjxo1-long',
      'private-editor-15-bbee84142-46a4-541d-96b1-87c53588ab99',
      'private-editor-9-custom-long-workspace-name-to-retain',
    ]
    catalog.items = catalog.items.map((item, index) => ({
      ...item,
      name: names[index],
      resource_class: index < 2 ? 'private-editor-default' : 'standard-2c4g',
      runtime_pool_name: 'Panel Local',
      runtime_placement_available: true,
    }))
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => url.endsWith('/admin/workspaces') ? catalog : baseGet(url))
    const { wrapper } = mountManager({ get })
    await flushPromises()

    const cards = wrapper.findAll('.workspace-card')
    expect(cards).toHaveLength(3)
    for (const card of cards) {
      expect(card.get('.workspace-card__meta-pool').text()).toBe('Panel Local')
      expect(card.get('.workspace-card__meta-placement').text()).toBe('(已分配)')
    }
    for (const [index, card] of cards.entries()) {
      const environment = card.get('.workspace-card__meta-environment')
      expect(environment.attributes('title')).toBe(`code-server v3 · ${names[index]}`)
      expect(environment.text()).toContain('code-server v3')
      if (index < 2) {
        expect(environment.find('.workspace-card__meta-session').exists()).toBe(false)
      } else {
        expect(environment.get('.workspace-card__meta-session').text()).toContain(names[index])
      }
    }
    wrapper.unmount()
  })

  it('默认进入卡片视图，不含多选框，通过 SSE 遥测接口展示资源使用率且 GPU 按需显示', async () => {
    const baseGet = defaultGet()
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/admin/workspaces/telemetry')) {
        return {
          sampled_at: '2026-08-20T09:30:00Z',
          items: [
            {
              workspace_id: '0d9c8b7a-6f5e-4d3c-8b7a-6f5e4d3c2b1a',
              state: 'running',
              cpu_percent: 42.5,
              cpu_limit_millicores: 4000,
              memory_used_bytes: 2 * 1024 ** 3,
              memory_limit_bytes: 8 * 1024 ** 3,
              memory_percent: 25,
              storage_used_bytes: 4 * 1024 ** 3,
              storage_quota_bytes: 20 * 1024 ** 3,
              storage_percent: 20,
              storage_status: 'within_limit',
              network_ingress_bytes: 2048,
              network_egress_bytes: 4096,
              network_peak_connections: 3,
              gpu_percent: 68,
              gpu_memory_used_bytes: 6 * 1024 ** 3,
              gpu_memory_total_bytes: 16 * 1024 ** 3,
              gpu_count: 1,
              sampled_at: '2026-08-20T09:30:00Z',
            },
          ],
        }
      }
      return baseGet(url)
    })
    const post = vi.fn(async (url: string) => {
      if (url.endsWith('/admin/workspaces/telemetry-stream/ticket')) {
        return {
          url: '/api/plugins/training-workspace/streams/sse?ticket=mock',
          expires_at: Math.floor(Date.now() / 1000) + 300,
          stream_id: 'admin/workspaces/telemetry',
        }
      }
      return { workspace: makeWorkspace() }
    })
    const { wrapper } = mountManager({ get, post })
    await flushPromises()

    // 默认直接展示卡片视图，且卡片视图无多选框、无批量操作栏
    expect(wrapper.find('.workspace-cards__grid').exists()).toBe(true)
    expect(wrapper.find('.workspace-card__checkbox').exists()).toBe(false)
    expect(wrapper.find('.workspace-manager__batch-bar').exists()).toBe(false)
    expect(get).toHaveBeenCalledWith(expect.stringContaining('/admin/workspaces/telemetry'), expect.anything())
    expect(post).toHaveBeenCalledWith(expect.stringContaining('/admin/workspaces/telemetry-stream/ticket'), {}, expect.anything())
    const cards = wrapper.findAll('.workspace-card')
    expect(cards.length).toBe(3)
    // 有 GPU 指标的卡片显示 GPU，其余卡片不显示 GPU
    expect(cards[1].text()).toContain('42.5%')
    expect(cards[1].text()).toContain('GPU')
    expect(cards[1].text()).toContain('68%')
    expect(cards[0].text()).not.toContain('GPU')

    // 切换到列表视图后不展示卡片网格
    await switchToTableView(wrapper)
    expect(wrapper.find('.workspace-cards__grid').exists()).toBe(false)
    wrapper.unmount()
  })
})
