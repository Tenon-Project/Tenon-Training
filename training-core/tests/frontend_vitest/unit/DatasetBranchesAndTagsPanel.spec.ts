import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetBranchesAndTagsPanel from '../../../frontend/components/DatasetBranchesAndTagsPanel.vue'

const DATASET_ID = 'dataset-1'
const BRANCH_ID = 'branch-exp'
const TAG_ID = 'tag-1'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function vuetify() {
  return createVuetify({ components, defaults: { VDialog: { attach: true, transition: false } } })
}

interface Ctx {
  wrapper: VueWrapper
  post: ReturnType<typeof vi.fn>
  confirm: ReturnType<typeof vi.fn>
  notify: ReturnType<typeof vi.fn>
}

async function render(postData: unknown, post = vi.fn()): Promise<Ctx> {
  const confirm = vi.fn(async () => true)
  const notify = vi.fn()
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(DatasetBranchesAndTagsPanel, {
        datasetId: DATASET_ID,
        defaultBranchId: 'branch-main',
        branches: [
          { id: 'branch-main', name: 'main', head_version_id: 'v1', created_at: null },
          { id: BRANCH_ID, name: 'exp-a', head_version_id: 'v2', created_at: null },
        ],
        tags: [{ id: TAG_ID, name: 'release-1', version_id: 'v1', message: '', created_at: null }],
        versions: [
          { id: 'v1', version: 'v1' },
          { id: 'v2', version: 'v2' },
        ],
        canWrite: true,
        canAdmin: true,
      }),
    }),
  }), {
    global: {
      plugins: [vuetify()],
      provide: {
        httpClient: { get: vi.fn(async () => ({ status: 1, data: {} })), post },
        pluginFrontendHost: { notify, confirm },
      },
    },
  })
  await flushPromises()
  post.mockImplementation(async () => ({ status: 1, data: postData }))
  return { wrapper, post, confirm, notify }
}

function deleteButton(wrapper: VueWrapper, rowText: string) {
  const row = wrapper.findAll('.refs-row').find(el => el.text().includes(rowText))
  expect(row, `未找到含「${rowText}」的行`).toBeTruthy()
  const button = row!.find('button[title="删除"]')
  expect(button.exists(), '行内未找到删除按钮').toBe(true)
  return button
}

describe('数据集分支/标签删除（E39：审批门控 pending 不得谎报成功）', () => {
  it('删除分支返回 pending 时：提示待审批、不报成功、不触发列表刷新', async () => {
    const ctx = await render({ deleted: false, state: 'pending_approval', approval_id: 'APP-1' })
    await deleteButton(ctx.wrapper, 'exp-a').trigger('click')
    await flushPromises()
    expect(ctx.post).toHaveBeenCalledTimes(1)
    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/datasets/${DATASET_ID}/branches/${BRANCH_ID}/delete`), {},
    )
    const calls = ctx.notify.mock.calls as unknown as Array<[string, string]>
    expect(calls.at(-1)?.[0]).toContain('审批')
    expect(calls.at(-1)?.[1]).toBe('warning')
    // 不得出现「已删除」成功文案
    expect(calls.some(call => call[0].includes('已删除'))).toBe(false)
    ctx.wrapper.unmount()
  })

  it('删除分支批准执行时：提示已删除并触发列表刷新', async () => {
    const ctx = await render({ deleted: true, branch_id: BRANCH_ID })
    const emitChanged = vi.fn()
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(DatasetBranchesAndTagsPanel, {
          datasetId: DATASET_ID,
          defaultBranchId: 'branch-main',
          branches: [{ id: BRANCH_ID, name: 'exp-a', head_version_id: 'v2' }],
          tags: [],
          versions: [],
          canWrite: true,
          canAdmin: true,
          onChanged: emitChanged,
        }),
      }),
    }), {
      global: {
        plugins: [vuetify()],
        provide: {
          httpClient: {
            get: vi.fn(async () => ({ status: 1, data: {} })),
            post: vi.fn(async () => ({ status: 1, data: { deleted: true, branch_id: BRANCH_ID } })),
          },
          pluginFrontendHost: { notify: vi.fn(), confirm: vi.fn(async () => true) },
        },
      },
    })
    await flushPromises()
    await deleteButton(wrapper, 'exp-a').trigger('click')
    await flushPromises()
    expect(emitChanged).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('删除标签返回 pending 时：提示待审批且保留原数据', async () => {
    const ctx = await render({ deleted: false, state: 'pending_approval', approval_id: 'APP-2' })
    await deleteButton(ctx.wrapper, 'release-1').trigger('click')
    await flushPromises()
    expect(ctx.post).toHaveBeenCalledWith(
      expect.stringContaining(`/datasets/${DATASET_ID}/tags/${TAG_ID}/delete`), {},
    )
    const calls = ctx.notify.mock.calls as unknown as Array<[string, string]>
    expect(calls.at(-1)?.[1]).toBe('warning')
    expect(calls.some(call => call[0].includes('已删除'))).toBe(false)
    ctx.wrapper.unmount()
  })

  it.each(['exp-a', 'release-1'])('离开数据集后不执行尚未确认的删除 %s', async row => {
    const ctx = await render({ deleted: true })
    let approve!: (value: boolean) => void
    ctx.confirm.mockImplementationOnce(() => new Promise<boolean>(resolve => { approve = resolve }))
    await deleteButton(ctx.wrapper, row).trigger('click')
    await flushPromises()
    ctx.wrapper.unmount()
    approve(true)
    await flushPromises()
    expect(ctx.post).not.toHaveBeenCalled()
  })

  it('确认对话框取消时不发起删除请求', async () => {
    const post = vi.fn()
    const confirm = vi.fn(async () => false)
    const notify = vi.fn()
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(DatasetBranchesAndTagsPanel, {
          datasetId: DATASET_ID,
          defaultBranchId: 'branch-main',
          branches: [{ id: BRANCH_ID, name: 'exp-a', head_version_id: 'v2' }],
          tags: [{ id: TAG_ID, name: 'release-1', version_id: 'v1' }],
          versions: [],
          canWrite: true,
          canAdmin: true,
        }),
      }),
    }), {
      global: {
        plugins: [vuetify()],
        provide: {
          httpClient: { get: vi.fn(async () => ({ status: 1, data: {} })), post },
          pluginFrontendHost: { notify, confirm },
        },
      },
    })
    await flushPromises()
    await deleteButton(wrapper, 'exp-a').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
