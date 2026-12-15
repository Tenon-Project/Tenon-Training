import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import TensorBoardSessionsPanel from '../../../frontend/TensorBoardSessionsPanel.vue'

const stubs = Object.fromEntries(
  'VAlert VBtn VCard VCardActions VCardText VCardTitle VChip VDialog VList VListItem VListItemSubtitle VListItemTitle VProgressLinear VSpacer VTextField'
    .split(' ')
    .map(name => [name, { template: '<div><slot /><slot name="append" /></div>' }]),
)

describe('TensorBoardSessionsPanel (U-28)', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('polls preparing sessions until failed, displays error_message, and stops polling', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([{
        id: 'sess-1',
        project_id: 'proj-1',
        run_id: null,
        job_id: 'job-1',
        proxy_path: '/api/plugins/training-core/tensorboard-sessions/sess-1/proxy',
        status: 'preparing',
        error_message: '',
        owner_user_id: 1,
        owner_name: 'Admin',
        logdir_object_prefix: 'tb-events/job-1/',
        expires_at: null,
        last_accessed_at: null,
      }])
      .mockResolvedValueOnce([{
        id: 'sess-1',
        project_id: 'proj-1',
        run_id: null,
        job_id: 'job-1',
        proxy_path: '/api/plugins/training-core/tensorboard-sessions/sess-1/proxy',
        status: 'failed',
        error_message: 'TensorBoard 本地服务未进入运行态',
        owner_user_id: 1,
        owner_name: 'Admin',
        logdir_object_prefix: 'tb-events/job-1/',
        expires_at: null,
        last_accessed_at: null,
      }])

    const wrapper = mount(TensorBoardSessionsPanel, {
      props: { projectId: 'proj-1', jobId: 'job-1', canManage: true },
      global: {
        stubs,
        provide: {
          httpClient: { get, post: vi.fn() },
          pluginFrontendHost: { notify: vi.fn(), confirm: vi.fn().mockResolvedValue(true) },
          pluginSDK: { i18n: (_key: string, fallback?: string) => fallback || _key },
        },
      },
    })

    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('准备中')

    // 推进 3s 触发后台轮询，状态刷新为 failed 并展示 error_message
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('失败')
    expect(wrapper.text()).toContain('TensorBoard 本地服务未进入运行态')

    // 进入终态后不再继续轮询
    await vi.advanceTimersByTimeAsync(30000)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)

    wrapper.unmount()
  })
})
