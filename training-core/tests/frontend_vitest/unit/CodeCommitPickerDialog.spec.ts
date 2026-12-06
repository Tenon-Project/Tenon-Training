import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import CodeCommitPickerDialog from '../../../frontend/components/CodeCommitPickerDialog.vue'

const PROJECT_ID = 'project-1'
const REPOSITORY_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
const COMMIT_SHA = 'b'.repeat(40)

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function responseFor(url: string): unknown {
  if (url.includes('/code-repositories?project_id=')) {
    return { status: 1, data: { list: [{ id: REPOSITORY_ID, name: 'demo-repo', status: 'active' }] } }
  }
  if (url.includes(`/code-repositories/${REPOSITORY_ID}/branches`)) {
    return { status: 1, data: { list: [{ name: 'main', is_default: true }, { name: 'dev' }], default_branch: 'main' } }
  }
  if (url.includes('/commit-history')) {
    return {
      status: 1,
      data: {
        list: [{
          sha: COMMIT_SHA,
          short_sha: COMMIT_SHA.slice(0, 7),
          subject: 'feat: 第一个提交',
          author_name: 'alice',
          committed_at: '2026-01-02T00:00:00+00:00',
        }],
      },
    }
  }
  return { status: 1, data: {} }
}

async function render(post = vi.fn(async () => ({ status: 1, data: { id: 'snapshot-1', status: 'pending' } }))) {
  const get = vi.fn(async (url: string) => responseFor(url))
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(CodeCommitPickerDialog, {
        modelValue: true,
        projectId: PROJECT_ID,
        existingSnapshots: [],
        'onUpdate:modelValue': () => undefined,
      }),
    }),
  }), {
    global: {
      plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
      provide: { httpClient: { get, post }, pluginFrontendHost: { notify: vi.fn() } },
    },
  })
  await flushPromises()
  return { wrapper, get, post, dialog: wrapper.getComponent(CodeCommitPickerDialog) }
}

describe('代码提交选择对话框', () => {
  it('自动加载仓库、默认分支与该分支提交', async () => {
    const ctx = await render()
    expect(ctx.get.mock.calls.some(call => String(call[0]).includes('code-repositories'))).toBe(true)
    expect(ctx.get.mock.calls.some(call => String(call[0]).includes('/branches'))).toBe(true)
    expect(ctx.get.mock.calls.some(call => String(call[0]).includes('/commit-history'))).toBe(true)
    expect(ctx.wrapper.text()).toContain('feat: 第一个提交')
    expect(ctx.wrapper.text()).toContain(COMMIT_SHA.slice(0, 7))
    ctx.wrapper.unmount()
  })

  it('说明镜像由提交固化，源被强制推送也不影响本次训练', async () => {
    const ctx = await render()
    expect(ctx.wrapper.text()).toContain('不可变代码镜像')
    expect(ctx.wrapper.text()).toContain('强制推送')
    ctx.wrapper.unmount()
  })

  it('确认时按提交 SHA 创建镜像并返回选择结果', async () => {
    const ctx = await render()
    const confirmButton = ctx.wrapper.findAll('button').find(button => button.text().includes('使用该提交'))
    expect(confirmButton).toBeTruthy()
    await confirmButton!.trigger('click')
    await flushPromises()

    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/code-repositories/${REPOSITORY_ID}/commit-snapshot`),
      expect.objectContaining({ commit_sha: COMMIT_SHA, branch_name: 'main' }),
    )
    const emitted = ctx.dialog.emitted('selected')
    expect(emitted).toHaveLength(1)
    expect(emitted![0][0]).toEqual(expect.objectContaining({
      snapshotId: 'snapshot-1',
      commitSha: COMMIT_SHA,
      branch: 'main',
    }))
    ctx.wrapper.unmount()
  })

  it('提交投影为空时展示空态而不是空白区域', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/commit-history')) return { status: 1, data: { list: [] } }
      return responseFor(url)
    })
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(CodeCommitPickerDialog, {
          modelValue: true,
          projectId: PROJECT_ID,
          existingSnapshots: [],
          'onUpdate:modelValue': () => undefined,
        }),
      }),
    }), {
      global: {
        plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
        provide: { httpClient: { get, post: vi.fn() }, pluginFrontendHost: { notify: vi.fn() } },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('该分支还没有提交')
    wrapper.unmount()
  })

  it('已有同提交镜像时提示将复用', async () => {
    const get = vi.fn(async (url: string) => responseFor(url))
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(CodeCommitPickerDialog, {
          modelValue: true,
          projectId: PROJECT_ID,
          existingSnapshots: [{ id: 'snapshot-9', commit_sha: COMMIT_SHA, status: 'ready' }],
          'onUpdate:modelValue': () => undefined,
        }),
      }),
    }), {
      global: {
        plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
        provide: { httpClient: { get, post: vi.fn() }, pluginFrontendHost: { notify: vi.fn() } },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('已有代码镜像')
    wrapper.unmount()
  })
})

describe('上游不可用的错误提示', () => {
  it('503 不直接暴露 axios 原文，给出可行动说明', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.includes('/branches')) throw new Error('Request failed with status code 503')
      return { status: 1, data: { list: [{ id: 'repo-1', name: '训练代码', status: 'active', managed: true, can_browse_refs: true }] } }
    })
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(CodeCommitPickerDialog, {
          modelValue: true,
          projectId: 'project-1',
          existingSnapshots: [],
        }),
      }),
    }), {
      global: {
        plugins: [createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })],
        provide: { httpClient: { get, post: vi.fn() }, pluginFrontendHost: { notify: vi.fn() } },
      },
    })
    await flushPromises()

    expect(wrapper.text()).not.toContain('Request failed with status code')
    expect(wrapper.text()).toContain('代码平台暂时不可用')
    wrapper.unmount()
  })
})
