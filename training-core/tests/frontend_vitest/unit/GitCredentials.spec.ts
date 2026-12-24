import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'

const mockRouteQuery: Record<string, string> = { project_id: 'project-1' }
const pushed: Array<Record<string, unknown>> = []

vi.mock('vue-router', async () => {
  const { getCurrentInstance, reactive } = await import('vue')
  const routes = new WeakMap<object, { query: Record<string, string>; hash: string }>()
  function useRoute() {
    const instance = getCurrentInstance()!
    if (!routes.has(instance)) routes.set(instance, reactive({ query: { ...mockRouteQuery }, hash: '' }))
    return routes.get(instance)!
  }
  return {
    useRoute,
    useRouter: () => {
      const route = useRoute()
      return {
        back: vi.fn(),
        push: vi.fn(async (target: { query: Record<string, string> }) => {
          pushed.push(target)
          route.query = target.query
        }),
      }
    },
  }
})

import GitCredentials from '@plugin/GitCredentials.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function render(tokens: unknown[], sshKeys: unknown[], repositories: unknown[] = [], gitIdentity?: { name: string; email: string }) {
  const get = vi.fn(async (url: string) => {
    if (url.includes('code-repositories')) return { status: 1, data: { list: repositories } }
    return { status: 1, data: url.includes('ssh') ? { list: sshKeys } : { list: tokens, git_identity: gitIdentity } }
  })
  const post = vi.fn(async () => ({ status: 1, data: {} }))
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(GitCredentials),
    }),
  }), {
    global: {
      plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
      provide: { httpClient: { get, post }, pluginFrontendHost: { notify: vi.fn() } },
      stubs: { RouterLink: true },
    },
  })
  return { wrapper, get, post }
}

describe('Git 访问凭据页', () => {
  it('列出令牌与公钥，且不展示任何明文令牌', async () => {
    const { wrapper } = render(
      [{ id: 'token-1', name: '本机克隆', scope: 'read', token_prefix: 'smpgit_ab', expires_at: null, revoked_at: null, last_used_at: null }],
      [{ id: 'key-1', title: '笔记本', fingerprint: 'SHA256:abc', created_at: null, last_used_at: null }],
    )
    await flushPromises()

    expect(wrapper.text()).toContain('本机克隆')
    expect(wrapper.text()).toContain('笔记本')
    expect(wrapper.text()).toContain('smpgit_ab')
    wrapper.unmount()
  })

  it('仅展示宿主已核的本人 Git 提交配置', async () => {
    const { wrapper } = render([], [], [], { name: 'sm-u-7', email: 'actual@example.test' })
    await flushPromises()
    expect(wrapper.text()).toContain('sm-u-7')
    expect(wrapper.text()).toContain('actual@example.test')
    expect(wrapper.text()).toContain('复制 Git 配置')
    wrapper.unmount()
    const absent = render([], [])
    await flushPromises()
    expect(absent.wrapper.text()).not.toContain('Git 提交身份')
    absent.wrapper.unmount()
  })

  it('没有凭据时展示空状态而不是空白表格', async () => {
    const { wrapper } = render([], [])
    await flushPromises()

    expect(wrapper.text()).toMatch(/还没有/)
    wrapper.unmount()
  })

  it('令牌清单请求失败时展示失败状态而不是伪装空列表', async () => {
    const get = vi.fn(async () => {
      throw new Error('boom')
    })
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(GitCredentials) }),
    }), {
      global: {
        plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
        provide: { httpClient: { get, post: vi.fn() }, pluginFrontendHost: { notify: vi.fn() } },
        stubs: { RouterLink: true },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toMatch(/失败|重试|无法/)
    wrapper.unmount()
  })
})

describe('克隆地址', () => {
  it('展示项目仓库的克隆地址并标注平台托管', async () => {
    const { wrapper } = render([], [], [
      { id: 'repo-1', url: 'ssh://git@panel.test:443/proj/demo.git', managed: true },
    ])
    await flushPromises()

    expect(wrapper.text()).toContain('克隆地址')
    expect(wrapper.text()).toContain('ssh://git@panel.test:443/proj/demo.git')
    expect(wrapper.text()).toContain('平台托管')
    wrapper.unmount()
  })

  it('没有仓库时不渲染克隆地址区块', async () => {
    const { wrapper } = render([], [], [])
    await flushPromises()

    expect(wrapper.text()).not.toContain('克隆地址')
    wrapper.unmount()
  })

  it('仓库接口失败不影响凭据列表展示', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('code-repositories')) throw new Error('boom')
      return { status: 1, data: { list: [] } }
    })
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(GitCredentials) }),
    }), {
      global: {
        plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
        provide: { httpClient: { get, post: vi.fn() }, pluginFrontendHost: { notify: vi.fn() } },
        stubs: { RouterLink: true },
      },
    })
    await flushPromises()

    expect(wrapper.text()).not.toMatch(/凭据加载失败/)
    wrapper.unmount()
  })
})
