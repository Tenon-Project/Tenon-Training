import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useCvatConnections } from '../../../frontend/composables/useCvatConnections.ts'
import { parseCvatConnection } from '../../../frontend/composables/cvatConnectionParsers.ts'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const first = '94802e79-a693-4351-9603-b4a8975eaca1'
const second = 'c0d1e2f3-a4b5-4678-9012-abcdef123414'
function record(id = first, projectId = project) {
  return { id, project_id: projectId, name: '研发CVAT', base_url: 'https://cvat.example.invalid',
    organization_slug: '', enabled: true, token_configured: true, created_by_user_id: 1,
    last_test_status: 'never', last_tested_at: null, last_test_version: '', last_test_template_count: 0,
    last_test_error_code: '', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z' }
}
function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(get: ReturnType<typeof vi.fn>) {
  const projectId = ref(project)
  const notify = vi.fn()
  let list!: ReturnType<typeof useCvatConnections>
  const wrapper = mount(defineComponent({ setup() {
    list = useCvatConnections(projectId)
    return () => h('div')
  } }), { global: { provide: { httpClient: { get }, pluginFrontendHost: { notify } } } })
  return { wrapper, list, projectId, notify }
}

describe('CVAT连接目录边界', () => {
  it('UUID大小写与紧凑格式切换仍保持同一资源详情并可替换', async () => {
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] })
      .mockResolvedValueOnce({ items: [{ ...record(first.replaceAll('-', '').toUpperCase(), project.replaceAll('-', '')), name: '更新连接' }] })
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openDetails(ctx.list.connections.value[0])
    await ctx.list.load()
    expect(ctx.list.selectedConnection.value?.id).toBe(first)
    expect(ctx.list.selectedConnection.value?.name).toBe('更新连接')
    expect(ctx.list.detailsOpen.value).toBe(true)
    ctx.list.replaceConnection({ ...record(first.toUpperCase()), last_test_status: 'failed' })
    expect(ctx.list.selectedConnection.value?.last_test_status).toBe('failed')
    ctx.wrapper.unmount()
  })

  it('同项目刷新去重，写后强制刷新中止旧请求并忽略迟到结果', async () => {
    const old = deferred()
    const next = deferred()
    const get = vi.fn().mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise)
    const ctx = harness(get)
    const pending = ctx.list.load()
    expect(ctx.list.load()).toBe(pending)
    expect(get).toHaveBeenCalledTimes(1)
    const forced = ctx.list.load({ force: true })
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    old.resolve({ items: [record()] })
    await pending
    expect(ctx.list.connections.value).toEqual([])
    expect(ctx.list.busy.value).toBe(true)
    next.resolve({ items: [{ ...record(), name: '新结果' }] })
    expect(await forced).toBe(true)
    expect(ctx.list.connections.value[0].name).toBe('新结果')
    ctx.wrapper.unmount()
  })

  it('切项目清列表与详情，旧读取不得结束新loading或展示旧错误', async () => {
    const old = deferred()
    const next = deferred()
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] }).mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise)
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openDetails(ctx.list.connections.value[0])
    const pending = ctx.list.load()
    ctx.projectId.value = second
    expect(ctx.list.detailsOpen.value).toBe(false)
    expect(ctx.list.connections.value).toEqual([])
    expect(get.mock.calls[1][1].signal.aborted).toBe(true)
    old.reject(new Error('private late error'))
    await pending
    expect(ctx.list.loadError.value).toBe(false)
    expect(ctx.list.busy.value).toBe(true)
    next.resolve({ items: [record(second, second)] })
    await flushPromises()
    expect(ctx.list.connections.value[0].project_id).toBe(second)
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('读取失败显示错误并撤销详情，重试恢复真实空列表', async () => {
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] }).mockRejectedValueOnce(new Error('secret=value')).mockResolvedValueOnce({ items: [] })
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openDetails(ctx.list.connections.value[0])
    expect(await ctx.list.load()).toBe(false)
    expect(ctx.list.loadError.value).toBe(true)
    expect(ctx.list.selectedConnection.value).toBeNull()
    expect(await ctx.list.load()).toBe(true)
    expect(ctx.list.loadError.value).toBe(false)
    expect(ctx.list.loaded.value).toBe(true)
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('测试失败补读可保留同项目最后事实，但不接受新详情事件', async () => {
    const ctx = harness(vi.fn().mockResolvedValueOnce({ items: [record()] }).mockRejectedValueOnce(new Error('upstream failure')))
    await flushPromises()
    expect(await ctx.list.load({ preserveOnError: true })).toBe(false)
    expect(ctx.list.connections.value).toHaveLength(1)
    ctx.list.openDetails(ctx.list.connections.value[0])
    expect(ctx.list.detailsOpen.value).toBe(false)
    ctx.wrapper.unmount()
  })

  it.each([
    null, { items: 'invalid' }, { items: [record(first, second)] },
    { items: [record(), record()] }, { items: [record(), record(first.replaceAll('-', '').toUpperCase())] },
    { items: [{ ...record(), token: 'private' }] }, { items: [{ ...record(), enabled: 'false' }] },
    { items: [{ ...record(), last_test_status: 'invented' }] },
    { items: [{ ...record(), last_test_template_count: 1.5 }] },
    { items: [{ ...record(), last_tested_at: 'bad-date' }] },
    { items: [{ ...record(), base_url: 'https://user:private@cvat.example.invalid' }] },
  ])('畸形/跨项目/重复/敏感字段响应不成为成功或空态', async value => {
    const ctx = harness(vi.fn().mockResolvedValue(value))
    await flushPromises()
    expect(ctx.list.loaded.value).toBe(true)
    expect(ctx.list.loadError.value).toBe(true)
    expect(ctx.list.connections.value).toEqual([])
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('替换验证结果中止旧GET，详情同步，伪造与跨项目资源拒绝', async () => {
    const old = deferred()
    const get = vi.fn().mockResolvedValueOnce({ items: [record()] }).mockReturnValueOnce(old.promise).mockResolvedValueOnce({ items: [] })
    const ctx = harness(get)
    await flushPromises()
    ctx.list.openDetails(parseCvatConnection(record(second), project))
    expect(ctx.list.detailsOpen.value).toBe(false)
    ctx.list.openDetails(ctx.list.connections.value[0])
    const pending = ctx.list.load()
    expect(() => ctx.list.replaceConnection(record(first, second))).toThrow()
    ctx.list.replaceConnection({ ...record(), last_test_status: 'connected', last_test_version: '2.0' })
    expect(get.mock.calls[1][1].signal.aborted).toBe(true)
    old.resolve({ items: [record()] })
    await pending
    expect(ctx.list.selectedConnection.value?.last_test_status).toBe('connected')
    await ctx.list.load()
    expect(ctx.list.detailsOpen.value).toBe(false)
    ctx.wrapper.unmount()
  })

  it('卸载取消在途读取，迟到响应不更新状态或通知', async () => {
    const request = deferred()
    const get = vi.fn().mockReturnValue(request.promise)
    const ctx = harness(get)
    ctx.wrapper.unmount()
    expect(get.mock.calls[0][1].signal.aborted).toBe(true)
    request.reject(new Error('late secret'))
    await flushPromises()
    expect(ctx.list.loaded.value).toBe(false)
    expect(ctx.list.loadError.value).toBe(false)
    expect(await ctx.list.load()).toBe(false)
    expect(ctx.notify).not.toHaveBeenCalled()
  })
})
