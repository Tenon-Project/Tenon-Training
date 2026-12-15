import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import WorkspaceProjectSummary from '../../frontend/WorkspaceProjectSummary.vue'

const stubs = {
  VBtn: {
    props: ['disabled'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardText: { template: '<div><slot /></div>' },
  VIcon: { template: '<i aria-hidden="true" />' },
  VProgressCircular: { template: '<span class="progress" />' },
}

function mountSummary(options: {
  admin?: boolean
  canOpen?: boolean
  response?: unknown
  reject?: boolean
} = {}) {
  const get = vi.fn(async () => {
    if (options.reject) throw new Error('service unavailable')
    return options.response ?? { items: [] }
  })
  const wrapper = mount(WorkspaceProjectSummary, {
    props: { projectId: 'project-1', canOpen: options.canOpen ?? true },
    global: {
      provide: {
        httpClient: { get },
        pluginFrontendHost: {
          hasPermission: (permission: string) => options.admin === true && permission === 'plugin.manage',
        },
      },
      stubs,
    },
  })
  return { get, wrapper }
}

describe('WorkspaceProjectSummary', () => {
  it('shows the real admin running-workspace count and emits its open action', async () => {
    const { get, wrapper } = mountSummary({
      admin: true,
      response: {
        items: [
          { id: 'workspace-1', name: 'editor-a', state: 'running', version: 1 },
          { id: 'workspace-2', name: 'editor-b', state: 'stopped', version: 1 },
        ],
      },
    })
    await flushPromises()

    expect(get).toHaveBeenCalledWith('/api/plugins/training-workspace/projects/project-1/workspaces', { signal: expect.any(AbortSignal) })
    expect(wrapper.text()).toContain('1 个运行中')
    expect(wrapper.text()).not.toContain('状态暂时不可用')
    await wrapper.get('button').trigger('click')
    expect(wrapper.emitted('open')).toHaveLength(1)
  })

  it('ignores workspace results from a previous project', async () => {
    const { get, wrapper } = mountSummary({ admin: true })
    await flushPromises()
    let finishOld: (value: { items: unknown[] }) => void = () => {}
    get.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
    await wrapper.setProps({ projectId: 'old-project' })
    await wrapper.setProps({ projectId: 'next-project' })
    finishOld({ items: [{ id: 'old-id', name: 'old workspace', state: 'running', version: 1 }] })
    await flushPromises()
    expect(wrapper.text()).toContain('暂无运行中的工作区')
    expect(wrapper.text()).not.toContain('1 个运行中')
    wrapper.unmount()
  })

  it('does not call a private endpoint when the user has no workspace permission', async () => {
    const { get, wrapper } = mountSummary({ admin: false })
    await flushPromises()

    expect(get).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('当前账户没有工作区访问权限')
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it('keeps malformed or failed responses retryable instead of showing a false empty state', async () => {
    const { get, wrapper } = mountSummary({
      admin: true,
      response: { items: [{ id: 'workspace-1', state: 'running', version: 1 }] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('工作区状态暂时不可用')
    expect(wrapper.text()).toContain('重试')
    expect(wrapper.text()).not.toContain('暂无运行中的工作区')
    expect(get).toHaveBeenCalledTimes(1)
  })
})
