import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useWorkspaceSessionDetails } from '../../frontend/composables/useWorkspaceSessionDetails.ts'
import type { SessionRow } from '../../frontend/types/workspaceSession.ts'

const first = '76805f10-386a-46b1-b94e-eddf28a813b4'
const second = 'b7e6a5f4-0c1d-4e2f-9a3b-5c6d7e8f9a0b'
function session(id = first): SessionRow {
  return { id, project_id: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', project_name: '图像分类平台',
    name: 'Vision editor', state: 'stopped', desired_state: 'stopped', runtime_pool_id: first,
    runtime_template_version_id: second, resource_class: 'cpu-small', version: 1, owner_user_id: 7,
    last_activity_at: null, last_started_at: null, idle_deadline: null, max_run_deadline: null,
    storage_logical_bytes: 0, storage_physical_bytes: 0, storage_inodes: 0, storage_usage_generation: 0,
    storage_measured_at: null, storage_status: 'unknown', storage_freshness: 'unknown', disk_quota_bytes: 0,
    disk_quota_inodes: 0, dirty_state: 'unknown', unsaved_file_count: 0, git_change_count: 0,
    active_terminal_count: 0, active_task_count: 0, debug_active: false, runtime_status_at: null,
    updated_at: '2026-08-20T08:00:00Z' }
}
function traffic(id = first) { return { workspace_id: id, window_count: 1, ingress_bytes: 1024, egress_bytes: 2048,
  peak_connections: 2, active_milliseconds: 1000, rate_limit_events: 0, backpressure_milliseconds: 0, abnormal_disconnects: 0 } }
function deferred() {
  let resolve!: (value: unknown) => void
  let reject!: (value: unknown) => void
  const promise = new Promise<unknown>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(get: ReturnType<typeof vi.fn>) {
  let details!: ReturnType<typeof useWorkspaceSessionDetails>
  const notify = vi.fn()
  const wrapper = mount(defineComponent({ setup() { details = useWorkspaceSessionDetails(); return () => h('div') } }), {
    global: { provide: { httpClient: { get }, pluginFrontendHost: { notify } } },
  })
  return { wrapper, details, notify }
}

describe('会话详情请求生命周期', () => {
  it('同作用域在途读取去重，关闭会中止且旧响应不能复原详情', async () => {
    const request = deferred()
    const get = vi.fn((_url: string, _config: Record<string, unknown>) => request.promise)
    const { wrapper, details } = harness(get)
    const opening = details.open('traffic', session())
    const repeated = details.open('traffic', session())
    expect(get).toHaveBeenCalledTimes(1)
    details.close()
    expect((get.mock.calls[0][1].signal as AbortSignal).aborted).toBe(true)
    request.resolve(traffic())
    await Promise.all([opening, repeated])
    expect(details.selected.value).toBeNull()
    expect(details.traffic.value).toBeNull()
    wrapper.unmount()
  })

  it('快速切换后旧响应不能清除新请求loading或覆盖资源', async () => {
    const a = deferred()
    const b = deferred()
    const get = vi.fn().mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const { wrapper, details } = harness(get)
    const readingA = details.open('traffic', session())
    const readingB = details.open('traffic', session(second))
    a.resolve(traffic())
    await readingA
    expect(details.loading.value).toBe(true)
    expect(details.traffic.value).toBeNull()
    b.resolve(traffic(second))
    await readingB
    expect(details.traffic.value?.workspace_id).toBe(second)
    expect(details.loading.value).toBe(false)
    wrapper.unmount()
  })

  it('读取失败不是空态，重试清旧错误且只显示当前结果', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('secret=private-runtime')).mockResolvedValueOnce(traffic())
    const { wrapper, details, notify } = harness(get)
    await details.open('traffic', session())
    expect(details.error.value).toBe('无法加载流量用量，请重试。')
    expect(details.traffic.value).toBeNull()
    await details.refresh()
    expect(details.error.value).toBe('')
    expect(details.traffic.value?.window_count).toBe(1)
    expect(notify).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('卸载后异常响应不得通知或更新详情', async () => {
    const request = deferred()
    const { wrapper, details, notify } = harness(vi.fn(() => request.promise))
    const reading = details.open('operations', session())
    wrapper.unmount()
    request.reject(new Error('late failure'))
    await reading
    await flushPromises()
    expect(details.selected.value).toBeNull()
    expect(details.error.value).toBe('')
    expect(notify).not.toHaveBeenCalled()
  })
})
