import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import WorkspacePrivateEditorEntry from '../../frontend/WorkspacePrivateEditorEntry.vue'
import zhCNMessages from '../../frontend/i18n/zh-CN.json'

const exchangeWorkspaceSession = vi.hoisted(() => vi.fn(async () => undefined))
let lastPopup: Window | null
function mockPopup(): Window {
  const tab = {opener:null,closed:false,location:{href:'about:blank'},document:document.implementation.createHTMLDocument('IDE'),close:vi.fn(()=>{tab.closed=true})}
  lastPopup=tab as unknown as Window
  return lastPopup
}

vi.mock('../../frontend/composables/workspaceSession.ts', () => ({
  exchangeWorkspaceSession,
}))

const i18n = createI18n({
  legacy: false,
  locale: 'zh-CN',
  fallbackLocale: 'zh-CN',
  messages: { 'zh-CN': zhCNMessages },
})

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  EditorOpenProgressDialog: passThrough,
  VBtn: {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: passThrough,
  VCardText: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VIcon: passThrough,
  VProgressCircular: passThrough,
}

const projectId = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const stoppedWorkspace = {
  id: '76805f10-386a-46b1-b94e-eddf28a813b4',
  name: 'private-editor-42',
  state: 'stopped',
  version: 3,
  last_activity_at: null,
}
const runningWorkspace = { ...stoppedWorkspace, state: 'running', version: 4 }
const ticket = {
  ticket: 'wrt2.private-editor-ticket',
  workspace_id: stoppedWorkspace.id,
  expires_at: 4_102_444_800,
  session_exchange_url: 'https://ws-76805f10386a46b1b94eeddf28a813b4.example.test/_session',
  ide_url: 'https://ws-76805f10386a46b1b94eeddf28a813b4.example.test/',
}

function mountEntry(options: {
  repositoryId?: string
  embedded?: boolean
  canWrite?: boolean
  canManageQuota?: boolean
  get?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
} = {}) {
  const get = options.get || vi.fn(async () => ({ workspace: stoppedWorkspace }))
  const post = options.post || vi.fn(async (url: string, _payload?: unknown) => (
    url.endsWith('/ide-ticket') ? ticket : { workspace: runningWorkspace }
  ))
  const notify = vi.fn()
  const wrapper = mount(WorkspacePrivateEditorEntry, {
    props: { projectId, repositoryId: options.repositoryId, embedded: options.embedded, ...(options.embedded ? { navigationWindow: mockPopup() } : {}) },
    global: {
      provide: {
        httpClient: { get, post },
        pluginSDK: { i18n: (key: string, params?: Record<string, string | number>) => i18n.global.t(key, params ?? {}) },
        pluginFrontendHost: {
          notify,
          hasPermission: (permission: string) => permission === 'plugin.manage' ? options.canManageQuota === true : options.canWrite !== false,
        },
      },
      plugins: [i18n],
      stubs,
    },
  })
  return { get, post, wrapper, notify }
}

beforeEach(() => {
  lastPopup = null
  vi.spyOn(window,'open').mockImplementation(() => mockPopup())
  exchangeWorkspaceSession.mockReset()
  exchangeWorkspaceSession.mockResolvedValue(undefined)
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('WorkspacePrivateEditorEntry', () => {
  it('stops only after confirmation and waits for the old workspace before opening the selection', async () => {
    const repositoryId = '11111111-1111-4111-8111-111111111111'
    const get = vi.fn().mockRejectedValueOnce(new Error('training_workspace.repository_mismatch'))
      .mockResolvedValueOnce({ workspace: runningWorkspace })
      .mockResolvedValueOnce({ workspace: stoppedWorkspace })
      .mockResolvedValueOnce({ workspace: null })
    const { wrapper, post } = mountEntry({ get, repositoryId, embedded: true })
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    const dialog = wrapper.findComponent(passThrough)
    dialog.vm.$emit('switchWorkspace')
    dialog.vm.$emit('switchWorkspace')
    await flushPromises()
    expect(post.mock.calls.map(call => call[1])).toEqual([
      { repository_id: repositoryId, stop_workspace_id: runningWorkspace.id, expected_version: 4 },
      { repository_id: repositoryId }, { repository_id: repositoryId },
    ])
    wrapper.unmount()
  })

  it('reports a save-blocked switch without reopening or restarting the old workspace', async () => {
    const repositoryId = '11111111-1111-4111-8111-111111111111'
    const get = vi.fn().mockRejectedValueOnce(new Error('training_workspace.repository_mismatch'))
      .mockResolvedValueOnce({ workspace: runningWorkspace })
      .mockResolvedValueOnce({ workspace: { ...runningWorkspace, version: 6 } })
      .mockResolvedValueOnce({ items: [{ workspace_id: runningWorkspace.id, kind: 'stop', state: 'failed', error_code: 'runtime_stop_save_blocked' }] })
    const { wrapper, post } = mountEntry({ get, repositoryId, embedded: true })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    dialog.vm.$emit('switchWorkspace')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(get.mock.calls.at(-1)?.[0]).toMatch(/operations\?limit=1$/)
    expect(dialog.attributes('error-message')).toContain('工作区仍在运行')
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('creates an absent workspace without confirmation', async () => {
    const { post } = mountEntry({ get: vi.fn(async () => ({ workspace: null })) })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    expect(exchangeWorkspaceSession).toHaveBeenCalledTimes(1)
  })

  it('opens the restricted recovery runtime without starting a normal editor', async () => {
    const recovery = { ...runningWorkspace, storage_recovery_mode: true, storage_status: 'over_limit', desired_disk_bytes: 10, storage_logical_bytes: 20 }
    const { wrapper, post } = mountEntry({ get: vi.fn(async () => ({ workspace: recovery })) })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toMatch(/ide-ticket$/)
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(recovery.id, ticket, lastPopup!.document)
    wrapper.unmount()
  })

  it('only exchanges a ticket for an already running editor', async () => {
    const { post } = mountEntry({ get: vi.fn(async () => ({ workspace: runningWorkspace })) })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toMatch(/ide-ticket$/)
    expect(exchangeWorkspaceSession).toHaveBeenCalledTimes(1)
  })

  it('waits for runtime reconciliation before resuming a stale session', async () => {
    vi.useFakeTimers()
    const get = vi.fn().mockResolvedValueOnce({ workspace: runningWorkspace })
      .mockResolvedValue({ workspace: { ...runningWorkspace, state: 'failed' } })
    const post = vi.fn().mockRejectedValueOnce({ response: { status: 500 } })
      .mockResolvedValueOnce({ workspace: runningWorkspace }).mockResolvedValueOnce(ticket)
    const { wrapper } = mountEntry({ get, post })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(3)
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(runningWorkspace.id, ticket, lastPopup!.document)
    wrapper.unmount()
  })

  it('passes the selected repository to reads, preparation and tickets', async () => {
    const repositoryId = '11111111-1111-4111-8111-111111111111'
    const { wrapper, get, post } = mountEntry({ repositoryId })
    await flushPromises()
    expect(get).toHaveBeenCalledWith(expect.stringContaining(`repository_id=${repositoryId}`), expect.anything())
    expect(wrapper.text()).not.toContain('准备编辑环境')
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls.every(call => call[1] && JSON.stringify(call[1]) === JSON.stringify({ repository_id: repositoryId }))).toBe(true)
  })

  it('rejects malformed selection before requesting or opening another repository', async () => {
    const { wrapper, get, post } = mountEntry({ repositoryId: '../another-project' })
    await flushPromises()
    expect(wrapper.text()).toContain('仓库链接无效')
    expect(get).not.toHaveBeenCalled(); expect(post).not.toHaveBeenCalled()
  })

  it('shows the explicit safe reason when named storage cannot enforce the new capacity', async () => {
    const get=vi.fn(async()=>({workspace:stoppedWorkspace}))
    const post=vi.fn().mockRejectedValue({response:{status:409,data:{message:'storage backend does not support an enforceable capacity change'}}})
    const {wrapper}=mountEntry({get,post})
    await flushPromises()
    expect(wrapper.text()).toContain('当前节点的存储后端不支持安全调整容量，文件已保留')
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('shows exact scoped quota amounts for a standalone authorized quota manager without retrying', async () => {
    vi.useFakeTimers()
    const get = vi.fn(async () => ({ workspace: null }))
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: {
      code: 'training_workspace.storage_quota_exceeded', retryable: false, message: 'private raw detail',
      details: { requested_bytes: 21474836480, remaining_bytes: 10724108856, scope: 'user', token: 'hidden' },
    } } })
    const { wrapper } = mountEntry({ get, post, canManageQuota: true })
    await flushPromises()
    expect(wrapper.text()).toContain('用户存储额度不足')
    expect(wrapper.text()).toContain('本次申请：20 GiB')
    expect(wrapper.text()).toContain('当前剩余：9.99 GiB')
    expect(wrapper.find('[href="/plugins/training-core/pools/users"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('private raw detail')
    expect(wrapper.text()).not.toContain('hidden')
    await vi.advanceTimersByTimeAsync(20_000)
    expect(post).toHaveBeenCalledTimes(1)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('keeps the known request but never a remaining balance without an authenticated quota scope', async () => {
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: {
      code: 'training_workspace.storage_quota_exceeded', retryable: false,
      details: { requested_bytes: 21474836480, remaining_bytes: 10724108856 },
    } } })
    const { wrapper } = mountEntry({ embedded: true, post })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain('本次申请：20 GiB')
    expect(dialog.attributes('error-message')).not.toContain('当前剩余')
    wrapper.unmount()
  })

  it('shows scoped start quota inline with remaining only and offers no link to an ordinary user', async () => {
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: {
      code: 'training_workspace.storage_quota_unavailable', retryable: false,
      details: { scope: 'project', remaining_bytes: 0 },
    } } })
    const { wrapper } = mountEntry({ embedded: true, post })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain('项目存储额度不足')
    expect(dialog.attributes('error-message')).toContain('当前剩余：0 GiB')
    expect(dialog.attributes('error-message')).not.toContain('本次申请')
    expect(dialog.attributes('error-message')).toContain('请联系管理员')
    expect(dialog.attributes('quota-settings')).toBe('false')
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('does not retry a storage quota rejection while exchanging an IDE ticket, or show unverified amounts', async () => {
    vi.useFakeTimers()
    const get = vi.fn(async () => ({ workspace: runningWorkspace }))
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: {
      code: 'training_workspace.storage_quota_exceeded', retryable: false,
      details: { scope: 'invalid', requested_bytes: 21474836480, remaining_bytes: -1 },
    } } })
    const { wrapper } = mountEntry({ get, post, embedded: true, canManageQuota: true })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain('存储额度不足')
    expect(dialog.attributes('error-message')).not.toContain('GiB')
    expect(dialog.attributes('quota-settings')).toBe('true')
    await vi.advanceTimersByTimeAsync(30_000)
    expect(post).toHaveBeenCalledTimes(1)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('does not recognize a quota code with a nonquota HTTP status or echo raw diagnostics', async () => {
    const get = vi.fn().mockRejectedValue({ response: { status: 502, data: {
      code: 'training_workspace.storage_quota_exceeded', message: 'protected raw secret',
      details: { scope: 'user', requested_bytes: 123, remaining_bytes: 0 },
    } } })
    const { wrapper } = mountEntry({ get, canManageQuota: true })
    await flushPromises()
    expect(wrapper.text()).toContain('编辑环境未能准备完成')
    expect(wrapper.text()).not.toContain('存储额度不足')
    expect(wrapper.text()).not.toContain('protected raw secret')
    expect(wrapper.find('[href="/plugins/training-core/pools/users"]').exists()).toBe(false)
    wrapper.unmount()
  })

  const capacityFailure = {
    code: 'runtime_pool_capacity_unavailable',
    details: {
      dimensions: ['memory'], scope: 'pool',
      requested: { cpu_millicores: 2000, memory_bytes: 4 * 1024 ** 3, disk_bytes: 20 * 1024 ** 3 },
      available: { cpu_millicores: 2000, memory_bytes: 0, disk_bytes: 30 * 1024 ** 3, running_slots: 1, starting_slots: 1 },
    },
  }
  const capacityFailedWorkspace = { ...stoppedWorkspace, state: 'failed', version: 5 }

  it('stops a pending opening on a typed capacity failure from the next poll, without an automatic recovery POST', async () => {
    vi.useFakeTimers()
    const get = vi.fn().mockResolvedValueOnce({ workspace: stoppedWorkspace })
      .mockResolvedValue({ workspace: capacityFailedWorkspace, start_failure: capacityFailure })
    const post = vi.fn().mockResolvedValue({ workspace: { ...stoppedWorkspace, state: 'starting' } })
    const { wrapper } = mountEntry({ get, post, embedded: true })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1100)
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain('编辑环境资源暂时不足')
    expect(dialog.attributes('error-message')).toContain('内存（GiB）：本次需要 4，当前可用 0')
    expect(dialog.attributes('error-message')).not.toContain('存储额度不足')
    expect(dialog.attributes('error-message')).toContain('手动重试')
    await vi.advanceTimersByTimeAsync(30_000)
    expect(post).toHaveBeenCalledTimes(1)
    expect(get).toHaveBeenCalledTimes(2)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('offers one explicit retry for an old terminal capacity failure and does not loop if it fails again', async () => {
    vi.useFakeTimers()
    const get = vi.fn().mockResolvedValue({ workspace: capacityFailedWorkspace, start_failure: capacityFailure })
    const post = vi.fn().mockResolvedValue({ workspace: capacityFailedWorkspace, start_failure: capacityFailure })
    const { wrapper } = mountEntry({ get, post, embedded: true })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain('编辑环境资源暂时不足')
    expect(post).not.toHaveBeenCalled()
    dialog.vm.$emit('retry')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(dialog.attributes('error-message')).toContain('当前可用 0')
    await vi.advanceTimersByTimeAsync(30_000)
    expect(post).toHaveBeenCalledTimes(1)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('allows explicit retry after capacity returns and opens the original workspace only once', async () => {
    vi.useFakeTimers()
    const get = vi.fn().mockResolvedValueOnce({ workspace: capacityFailedWorkspace, start_failure: capacityFailure })
      .mockResolvedValueOnce({ workspace: capacityFailedWorkspace, start_failure: capacityFailure })
      .mockResolvedValue({ workspace: runningWorkspace })
    const post = vi.fn().mockResolvedValueOnce({ workspace: { ...stoppedWorkspace, state: 'starting' }, start_failure: null })
      .mockResolvedValueOnce(ticket)
    const { wrapper } = mountEntry({ get, post, embedded: true })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(post).not.toHaveBeenCalled()
    dialog.vm.$emit('retry')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1100)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[0][0]).toMatch(/\/editor$/)
    expect(post.mock.calls[1][0]).toMatch(/\/editor\/ide-ticket$/)
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(runningWorkspace.id, ticket, lastPopup!.document)
    wrapper.unmount()
  })

  it.each([
    ['runtime_pool_missing', '编辑运行环境已不存在'],
    ['runtime_pool_down', '编辑运行环境不可用'],
    ['runtime_pool_draining', '正在维护排空'],
    ['runtime_pool_placement_unavailable', '暂无符合当前编辑环境要求的可用节点'],
  ])('distinguishes terminal runtime reason %s and never renders raw fields', async (code, label) => {
    const get = vi.fn().mockResolvedValue({ workspace: capacityFailedWorkspace, start_failure: {
      code, details: { message: 'secret hostId', available: { memory_bytes: 0 }, dimensions: ['memory'] },
    } })
    const { wrapper, post } = mountEntry({ get, embedded: true })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain(label)
    expect(dialog.attributes('error-message')).not.toContain('secret')
    expect(dialog.attributes('error-message')).not.toContain('当前可用')
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('recognizes synchronous typed 409 as terminal, rejects bogus aggregate scope, and never echoes diagnostics', async () => {
    vi.useFakeTimers()
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: {
      code: 'training_workspace.runtime_pool_capacity_unavailable', message: 'secret hostname',
      retryable: false, details: { dimensions: ['cpu', 'bad', 'disk', 'starting_slots'], scope: 'host_secret',
        requested: { cpu_millicores: 2000, disk_bytes: -1 }, available: { cpu_millicores: 0, starting_slots: 0 },
      },
    } } })
    const { wrapper } = mountEntry({ post, embedded: true })
    await flushPromises()
    const dialog = wrapper.findComponent(passThrough)
    expect(dialog.attributes('error-message')).toContain('CPU（核）：本次需要 2')
    expect(dialog.attributes('error-message')).not.toContain('当前可用')
    expect(dialog.attributes('error-message')).not.toContain('secret')
    expect(dialog.attributes('error-message')).not.toContain('bad')
    await vi.advanceTimersByTimeAsync(30_000)
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('does not expose new backend diagnostics as user-facing copy', async () => {
    const get = vi.fn().mockRejectedValue({ response: { status: 502, data: { message: 'private upstream https://git.internal/path?credential=value' } } })
    const { wrapper } = mountEntry({ get })
    await flushPromises()
    expect(wrapper.text()).toContain('编辑环境未能准备完成')
    expect(wrapper.text()).not.toContain('git.internal')
    expect(wrapper.text()).not.toContain('credential=value')
  })

  it('uses only the private editor endpoints and automatically continues to the IDE ticket', async () => {
    const { get, post, wrapper } = mountEntry()
    await flushPromises()

    expect(get).toHaveBeenCalledWith(expect.stringMatching(/\/projects\/.*\/editor$/), expect.anything())
    expect(wrapper.text()).not.toContain('准备编辑环境')
    await flushPromises()

    expect(post.mock.calls.map(([url]) => url)).toEqual([
      expect.stringMatching(/\/projects\/.*\/editor$/),
      expect.stringMatching(/\/projects\/.*\/editor\/ide-ticket$/),
    ])
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(stoppedWorkspace.id, ticket, lastPopup!.document)
    expect(post.mock.calls.some(([url]) => String(url).includes(`/workspaces/${stoppedWorkspace.id}/start`))).toBe(false)
  })

  it('does not call a private-editor API or expose an actionable control without write permission', async () => {
    const { get, post, wrapper } = mountEntry({ canWrite: false })
    await flushPromises()

    expect(wrapper.text()).toContain('没有打开编辑环境的权限')
    expect(get).not.toHaveBeenCalled()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('开始编辑')
  })

  it('does not expose another open button while a private session is being prepared', async () => {
    let resolveStart: ((value: { workspace: typeof runningWorkspace }) => void) | null = null
    const post = vi.fn((url: string) => {
      if (url.endsWith('/ide-ticket')) return Promise.resolve(ticket)
      return new Promise<{ workspace: typeof runningWorkspace }>(resolve => { resolveStart = resolve })
    })
    const { wrapper } = mountEntry({ post })
    await flushPromises()

    expect(wrapper.text()).not.toContain('准备编辑环境')
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)

    resolveStart?.({ workspace: runningWorkspace })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
  })

  it('reissues a start for the recreated session after the failed one is cleaned up in the same run', async () => {
    vi.useFakeTimers()
    const sessionA = { id: 'a1b2c3d4-0000-4000-8000-000000000001', name: 'private-editor-42', state: 'stopped', version: 3, last_activity_at: null }
    const sessionB = { id: 'b1b2c3d4-0000-4000-8000-000000000002', name: 'private-editor-42', state: 'stopped', version: 3, last_activity_at: null }
    // 读取序列（GET /editor 的完整结果对象）：A stopped（挂载）→ A deleting → 墓碑 → B provisioning → B stopped（已定态）
    const reads = [
      { workspace: sessionA },
      { workspace: { ...sessionA, state: 'deleting', version: 5 } },
      { workspace: null },
      { workspace: { ...sessionB, state: 'provisioning', version: 1 } },
      { workspace: sessionB },
    ]
    let readIndex = 0
    const get = vi.fn(async () => reads[Math.min(readIndex++, reads.length - 1)])
    // 提交序列：1 启动 A（启动失败，视图为 failed）→ 2 清理 A（deleting）→ 3 重建 B（provisioning）→
    // 4 新会话 B 的首次启动必须独立提交（回归断言核心：run16 中此处被按 run 的旧启动锁挡住）
    const editorPosts = [
      { workspace: { ...sessionA, state: 'failed', version: 4 } },
      { workspace: { ...sessionA, state: 'deleting', version: 5 } },
      { workspace: { ...sessionB, state: 'provisioning', version: 1 } },
      { workspace: { ...sessionB, state: 'running', version: 4 } },
    ]
    let editorPostIndex = 0
    const ticketB = { ...ticket, workspace_id: sessionB.id, ide_url: 'https://ws-b1b2c3d4000040008000000000000002.example.test/' }
    const post = vi.fn(async (url: string) => (
      url.endsWith('/ide-ticket') ? ticketB : editorPosts[Math.min(editorPostIndex++, editorPosts.length - 1)]
    ))
    const { wrapper } = mountEntry({ get, post })
    await flushPromises()
    const editorCalls = () => post.mock.calls.filter(([url]) => !String(url).endsWith('/ide-ticket')).length


    expect(wrapper.text()).not.toContain('准备编辑环境')
    await flushPromises()
    expect(editorCalls()).toBe(2) // 启动 A + 清理 A
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()

    // 轮询：A deleting → 墓碑 → 重建 B（provisioning）
    await vi.advanceTimersByTimeAsync(7_500)
    await flushPromises()
    expect(editorCalls()).toBe(3)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()

    // 轮询：B 定态 stopped —— 旧实现此处启动锁已被会话 A 消耗而永久卡死
    await vi.advanceTimersByTimeAsync(7_500)
    await flushPromises()
    expect(editorCalls()).toBe(4)
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(sessionB.id, ticketB, lastPopup!.document)
  })

  it('does not reissue start for the same stopped session while one start is in flight', async () => {
    vi.useFakeTimers()
    const get = vi.fn(async () => ({ workspace: stoppedWorkspace }))
    let editorPosts = 0
    const post = vi.fn(async (url: string) => {
      if (url.endsWith('/ide-ticket')) return ticket
      editorPosts += 1
      return { workspace: stoppedWorkspace } // 启动进行中，会话视图仍为 stopped
    })
    const { wrapper } = mountEntry({ get, post })
    await flushPromises()

    expect(wrapper.text()).not.toContain('准备编辑环境')
    await flushPromises()
    expect(editorPosts).toBe(1)

    await vi.advanceTimersByTimeAsync(15_000)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(15_000)
    await flushPromises()
    expect(editorPosts).toBe(1)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
  })
})

describe('embedded editor preparation', () => {
  it('keeps the original page and removes duplicate info notifications', async () => {
    const { wrapper, notify, post } = mountEntry({ embedded: true })
    await flushPromises()
    expect(wrapper.find('.workspace-editor-entry').exists()).toBe(false)
    expect(notify).not.toHaveBeenCalled()
    expect(post).toHaveBeenCalledTimes(2)
    expect(exchangeWorkspaceSession).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('cancels even during the first GET and ignores late responses', async () => {
    let finish!: (value: {workspace: typeof stoppedWorkspace}) => void
    const get = vi.fn((_url: string, _config?: unknown) => new Promise<{workspace: typeof stoppedWorkspace}>(r => { finish = r }))
    const { wrapper, post } = mountEntry({ embedded: true, get })
    const signal = get.mock.calls[0]?.[1] as {signal: AbortSignal}
    ;(wrapper.vm as unknown as { cancelOpening: () => void }).cancelOpening()
    expect(wrapper.emitted('close')).toHaveLength(1)
    expect(signal.signal.aborted).toBe(true)
    finish({workspace: stoppedWorkspace})
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('times out hanging preparation and aborts request without opening IDE', async () => {
    vi.useFakeTimers()
    const post = vi.fn((_url: string, _payload?: unknown, _config?: unknown) => new Promise(() => {}))
    const { wrapper } = mountEntry({ embedded: true, post })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(180001)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    const config = post.mock.calls[0]?.[2] as {signal: AbortSignal}
    expect(config.signal.aborted).toBe(true)
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})

describe('new editor tab', () => {
  it('does not create or issue a ticket until blocked popup is explicitly retried', async () => {
    vi.mocked(window.open).mockReturnValueOnce(null)
    const { wrapper, get, post } = mountEntry()
    await flushPromises()
    expect(get).not.toHaveBeenCalled()
    expect(post).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('编辑器标签页未能打开')
    await wrapper.find('button').trigger('click')
    await flushPromises()
    expect(exchangeWorkspaceSession).toHaveBeenCalledTimes(1)
    expect(exchangeWorkspaceSession.mock.calls[0][2]).toBe(lastPopup!.document)
    expect(lastPopup!.close).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('abandons polling and ticket creation when the reserved tab is closed', async () => {
    vi.useFakeTimers()
    let resolveGet!: (value: unknown) => void
    const get = vi.fn(() => new Promise(resolve => { resolveGet=resolve }))
    const {wrapper, post}=mountEntry({get, embedded:true})
    await flushPromises()
    lastPopup!.close()
    await vi.advanceTimersByTimeAsync(300)
    resolveGet({workspace:runningWorkspace})
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})


it('distinguishes missing storage configuration and provides the admin quota link', async () => {
  const post = vi.fn().mockRejectedValue({ response: { status: 409, data: {
    code: 'training_workspace.storage_quota_unconfigured', retryable: false,
    details: { requested_bytes: 21474836480 },
  } } })
  const { wrapper } = mountEntry({ embedded: true, post, canManageQuota: true })
  await flushPromises()
  const dialog = wrapper.findComponent(passThrough)
  expect(dialog.attributes('error-message')).toContain('存储额度尚未配置')
  expect(dialog.attributes('quota-settings')).toBe('true')
  expect(post).toHaveBeenCalledTimes(1)
  expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
  wrapper.unmount()
})


it('reopens exactly once after an explicitly confirmed storage recovery stop', async () => {
  vi.useFakeTimers()
  const recovery = { ...runningWorkspace, state: 'running', version: 5, storage_recovery_mode: true,
    storage_logical_bytes: 5 * 1024 ** 2, desired_disk_bytes: 20 * 1024 ** 3, storage_status: 'within_limit' }
  const recovered = { ...stoppedWorkspace, version: 6, storage_recovery_mode: false, storage_status: 'within_limit' }
  const normal = { ...runningWorkspace, version: 7, storage_recovery_mode: false }
  const get = vi.fn().mockResolvedValueOnce({ workspace: stoppedWorkspace })
    .mockResolvedValueOnce({ workspace: recovery })
    .mockResolvedValueOnce({ workspace: recovered, recovery_restart_required: true })
    .mockResolvedValue({ workspace: normal })
  const post = vi.fn().mockResolvedValueOnce({ workspace: { ...recovery, state: 'queued' } })
    .mockResolvedValueOnce({ workspace: normal }).mockResolvedValue(ticket)
  const { wrapper } = mountEntry({ get, post, embedded: true })
  await flushPromises()
  await vi.advanceTimersByTimeAsync(12000)
  await flushPromises()
  expect(post.mock.calls.filter(([url]) => !String(url).endsWith('/ide-ticket'))).toHaveLength(2)
  expect(exchangeWorkspaceSession).toHaveBeenCalledTimes(1)
  wrapper.unmount()
  vi.useRealTimers()
})

it('extends only a valid image-preparation phase and keeps a bounded opening deadline', async () => {
  vi.useFakeTimers()
  const started = Date.now()
  const marker = { started_at: new Date(started).toISOString(), deadline_at: new Date(started + 720_000).toISOString() }
  const get = vi.fn(async () => ({ workspace: { ...stoppedWorkspace, state: 'starting', version: 4 }, image_preparation: marker }))
  const { wrapper, post } = mountEntry({ embedded: true, get })
  await flushPromises()
  expect(wrapper.findComponent(passThrough).attributes('image-preparing')).toBe('true')
  await vi.advanceTimersByTimeAsync(180001)
  await flushPromises()
  expect(lastPopup?.closed).toBe(false)
  expect(exchangeWorkspaceSession).not.toHaveBeenCalled()
  expect(post).not.toHaveBeenCalled()
  await vi.advanceTimersByTimeAsync(540000)
  await flushPromises()
  expect(lastPopup?.closed).toBe(true)
  expect(wrapper.findComponent(passThrough).attributes('error-message')).toContain('镜像准备仍未完成')
  wrapper.unmount()
})
