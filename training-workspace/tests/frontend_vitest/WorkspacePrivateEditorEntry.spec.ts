import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import WorkspacePrivateEditorEntry from '../../frontend/WorkspacePrivateEditorEntry.vue'
import zhCNMessages from '../../frontend/i18n/zh-CN.json'

const exchangeWorkspaceSession = vi.hoisted(() => vi.fn(async () => undefined))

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
  ticket: 'wrt1.private-editor-ticket',
  workspace_id: stoppedWorkspace.id,
  expires_at: 4_102_444_800,
  session_exchange_url: 'https://ws-76805f10386a46b1b94eeddf28a813b4.example.test/_session',
  ide_url: 'https://ws-76805f10386a46b1b94eeddf28a813b4.example.test/',
}

function mountEntry(options: {
  repositoryId?: string
  canWrite?: boolean
  get?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
} = {}) {
  const get = options.get || vi.fn(async () => ({ workspace: stoppedWorkspace }))
  const post = options.post || vi.fn(async (url: string, _payload?: unknown) => (
    url.endsWith('/ide-ticket') ? ticket : { workspace: runningWorkspace }
  ))
  const wrapper = mount(WorkspacePrivateEditorEntry, {
    props: { projectId, repositoryId: options.repositoryId },
    global: {
      provide: {
        httpClient: { get, post },
        pluginSDK: { i18n: (key: string, params?: Record<string, string | number>) => i18n.global.t(key, params ?? {}) },
        pluginFrontendHost: {
          notify: vi.fn(),
          hasPermission: () => options.canWrite !== false,
        },
      },
      plugins: [i18n],
      stubs,
    },
  })
  return { get, post, wrapper }
}

beforeEach(() => {
  exchangeWorkspaceSession.mockReset()
  exchangeWorkspaceSession.mockResolvedValue(undefined)
})

describe('WorkspacePrivateEditorEntry', () => {
  it('passes the selected repository to reads, preparation and tickets', async () => {
    const repositoryId = '11111111-1111-4111-8111-111111111111'
    const { wrapper, get, post } = mountEntry({ repositoryId })
    await flushPromises()
    expect(get).toHaveBeenCalledWith(expect.stringContaining(`repository_id=${repositoryId}`), expect.anything())
    const prepare = wrapper.findAll('button').find(button => button.text().includes('准备编辑环境'))
    await prepare!.trigger('click'); await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls.every(call => call[1] && JSON.stringify(call[1]) === JSON.stringify({ repository_id: repositoryId }))).toBe(true)
  })

  it('rejects malformed selection before requesting or opening another repository', async () => {
    const { wrapper, get, post } = mountEntry({ repositoryId: '../another-project' })
    await flushPromises()
    expect(wrapper.text()).toContain('仓库链接无效')
    expect(get).not.toHaveBeenCalled(); expect(post).not.toHaveBeenCalled()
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
    const prepare = wrapper.findAll('button').find(button => button.text().includes('准备编辑环境'))
    expect(prepare).toBeDefined()
    await prepare!.trigger('click')
    await flushPromises()

    expect(post.mock.calls.map(([url]) => url)).toEqual([
      expect.stringMatching(/\/projects\/.*\/editor$/),
      expect.stringMatching(/\/projects\/.*\/editor\/ide-ticket$/),
    ])
    expect(exchangeWorkspaceSession).toHaveBeenCalledWith(stoppedWorkspace.id, ticket)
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

  it('rejects a second rapid open request while a private session is being prepared', async () => {
    let resolveStart: ((value: { workspace: typeof runningWorkspace }) => void) | null = null
    const post = vi.fn((url: string) => {
      if (url.endsWith('/ide-ticket')) return Promise.resolve(ticket)
      return new Promise<{ workspace: typeof runningWorkspace }>(resolve => { resolveStart = resolve })
    })
    const { wrapper } = mountEntry({ post })
    await flushPromises()

    const prepare = wrapper.findAll('button').find(button => button.text().includes('准备编辑环境'))
    await prepare!.trigger('click')
    await prepare!.trigger('click')
    expect(post).toHaveBeenCalledTimes(1)

    resolveStart?.({ workspace: runningWorkspace })
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
  })
})
