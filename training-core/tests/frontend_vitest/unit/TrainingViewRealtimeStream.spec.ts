import { defineComponent, h, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mockState = vi.hoisted(() => ({
  instances: [] as Array<{
    pluginId: string
    streamId: string
    options: { fetchTicket: () => Promise<{ url: string; expires_at: number }>; onStatus?: (s: string) => void }
    handler: ((event: { stream_id: string; event_type: string; data: Record<string, unknown> }) => void) | null
    closed: boolean
    connected: boolean
  }>,
}))

vi.mock('@tenon/plugin-sdk', () => ({
  PluginStreamClient: class MockPluginStreamClient {
    record: (typeof mockState.instances)[number]
    constructor(pluginId: string, streamId: string, options: { fetchTicket: () => Promise<{ url: string; expires_at: number }>; onStatus?: (s: string) => void }) {
      this.record = { pluginId, streamId, options, handler: null, closed: false, connected: false }
      mockState.instances.push(this.record)
    }
    onEvent(handler: (event: { stream_id: string; event_type: string; data: Record<string, unknown> }) => void) {
      this.record.handler = handler
    }
    async connect() {
      this.record.connected = true
      await this.record.options.fetchTicket()
      this.record.options.onStatus?.('open')
    }
    close() {
      this.record.closed = true
    }
  },
}))

import { useTrainingRealtimeStream } from '../../../frontend/composables/useTrainingRealtimeStream.ts'
import { useExperimentCatalog } from '../../../frontend/composables/useExperimentCatalog.ts'
import { useProjectActivityPage } from '../../../frontend/composables/useProjectActivityPage.ts'
import { standardUuid } from '../../../frontend/utils/uuid.ts'

describe('useTrainingRealtimeStream', () => {
  beforeEach(() => {
    mockState.instances.length = 0
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('校验同源票据、按 kind 节流合并事件并在卸载时关闭连接', async () => {
    const onUpdate = vi.fn()
    const post = vi.fn(async () => ({
      status: 1,
      data: {
        stream_id: 'projects/23631d4c-9a31-4891-ae51-71f553b22afa/telemetry',
        url: '/api/plugins/training-core/streams/projects/23631d4c-9a31-4891-ae51-71f553b22afa/telemetry/sse?ws_ticket=ok',
        expires_at: Math.floor(Date.now() / 1000) + 300,
      },
    }))

    const Harness = defineComponent({
      setup() {
        const target = ref({
          ticketUrl: '/api/plugins/training-core/projects/23631d4c-9a31-4891-ae51-71f553b22afa/telemetry-stream-ticket',
          expectedStreamId: 'projects/23631d4c-9a31-4891-ae51-71f553b22afa/telemetry',
          eventType: 'training.project.updated',
        })
        const active = ref(true)
        useTrainingRealtimeStream({
          target,
          active,
          kinds: ['jobs', 'experiments'],
          onUpdate,
          minRefreshIntervalMs: 2000,
        })
        return () => h('div')
      },
    })

    const wrapper = mount(Harness, {
      global: {
        provide: {
          httpClient: { post },
          pluginSDK: { pluginId: 'training-core' },
        },
      },
    })
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(mockState.instances.length).toBe(1)
    const inst = mockState.instances[0]
    expect(inst.connected).toBe(true)

    // 首次事件立即触发
    inst.handler?.({
      stream_id: inst.streamId,
      event_type: 'training.project.updated',
      data: { project_id: '23631d4c-9a31-4891-ae51-71f553b22afa', kind: 'jobs' },
    })
    expect(onUpdate).toHaveBeenCalledTimes(1)
    expect(onUpdate).toHaveBeenCalledWith('jobs')

    // 节流窗口内的重复事件合并为一次延迟触发
    inst.handler?.({
      stream_id: inst.streamId,
      event_type: 'training.project.updated',
      data: { project_id: '23631d4c-9a31-4891-ae51-71f553b22afa', kind: 'jobs' },
    })
    inst.handler?.({
      stream_id: inst.streamId,
      event_type: 'training.project.updated',
      data: { project_id: '23631d4c-9a31-4891-ae51-71f553b22afa', kind: 'experiments' },
    })
    expect(onUpdate).toHaveBeenCalledTimes(1)

    vi.advanceTimersByTime(2000)
    expect(onUpdate).toHaveBeenCalledTimes(3)
    expect(onUpdate).toHaveBeenLastCalledWith('experiments')

    wrapper.unmount()
    expect(inst.closed).toBe(true)
  })

  it('首次建立订阅时允许补查状态，重连仍只走标准 catchup', async () => {
    const onInitialOpen = vi.fn()
    const onCatchup = vi.fn()
    const onUpdate = vi.fn()
    const streamId = 'projects/23631d4c-9a31-4891-ae51-71f553b22afa/telemetry'
    const post = vi.fn(async () => ({
      status: 1,
      data: { stream_id: streamId, url: '/sse?ws_ticket=ok', expires_at: Math.floor(Date.now() / 1000) + 300 },
    }))
    const Harness = defineComponent({
      setup() {
        useTrainingRealtimeStream({
          target: ref({ ticketUrl: '/ticket', expectedStreamId: streamId, eventType: 'training.project.updated' }),
          active: ref(true),
          kinds: ['code'],
          onInitialOpen,
          onCatchup,
          onUpdate,
        })
        return () => h('div')
      },
    })
    const wrapper = mount(Harness, { global: { provide: { httpClient: { post }, pluginSDK: { pluginId: 'training-core' } } } })
    await flushPromises()
    const stream = mockState.instances[0]
    expect(onInitialOpen).toHaveBeenCalledTimes(1)
    stream.options.onStatus?.('open')
    expect(onInitialOpen).toHaveBeenCalledTimes(1)
    stream.handler?.({ stream_id: stream.streamId, event_type: 'training.project.updated', data: { kind: 'code' } })
    expect(onUpdate).toHaveBeenCalledWith('code')
    stream.options.onStatus?.('reconnecting')
    stream.options.onStatus?.('open')
    expect(onCatchup).toHaveBeenCalledTimes(1)
    expect(onInitialOpen).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('拒绝跨源票据 URL，不建立连接', async () => {
    const onUpdate = vi.fn()
    const post = vi.fn(async () => ({
      status: 1,
      data: {
        stream_id: 'users/7/projects-telemetry',
        url: 'https://evil.example.com/sse?ws_ticket=bad',
        expires_at: Math.floor(Date.now() / 1000) + 300,
      },
    }))

    const Harness = defineComponent({
      setup() {
        const target = ref({
          ticketUrl: '/api/plugins/training-core/projects/telemetry-stream-ticket',
          eventType: 'training.projects.updated',
        })
        const active = ref(true)
        useTrainingRealtimeStream({
          target,
          active,
          kinds: ['project'],
          onUpdate,
        })
        return () => h('div')
      },
    })

    const wrapper = mount(Harness, {
      global: {
        provide: {
          httpClient: { post },
          pluginSDK: { pluginId: 'training-core' },
        },
      },
    })
    await flushPromises()

    expect(mockState.instances.length).toBe(0)
    expect(onUpdate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('standardUuid 将 32 位与 36 位 UUID 规范化为标准带连字符小写格式', () => {
    expect(standardUuid('EAF33119B7754617B4DE9A2E939059DB')).toBe('eaf33119-b775-4617-b4de-9a2e939059db')
    expect(standardUuid('23631D4C-9A31-4891-AE51-71F553B22AFA')).toBe('23631d4c-9a31-4891-ae51-71f553b22afa')
    expect(standardUuid('invalid-id')).toBe('invalid-id')
    expect(standardUuid('')).toBe('')
  })

  it('useExperimentCatalog 静默后台刷新不清空状态、不触发 onReset、不闪烁 loading', async () => {
    const expId = 'eaf33119-b775-4617-b4de-9a2e939059db'
    const projId = '23631d4c-9a31-4891-ae51-71f553b22afa'
    let statusText = 'running'
    let runningCount = 1
    const onReset = vi.fn()
    const onLoaded = vi.fn(async () => {})

    const get = vi.fn(async (url: string) => {
      if (url.includes(`/experiments/${expId}`)) {
        return {
          status: 1,
          data: {
            id: expId,
            project_id: projId,
            name: 'exp-1',
            description: '',
            created_by_id: 1,
            created_by: { id: 1, username: 'admin', display_name: 'Admin' },
            created_at: '2026-12-25T10:00:00Z',
            updated_at: '2026-12-25T10:05:00Z',
            running_job_count: runningCount,
          },
        }
      }
      if (url.includes(`/projects/${projId}`)) {
        return { status: 1, data: { id: projId, name: 'proj-1' } }
      }
      return {
        status: 1,
        data: {
          list: [
            {
              id: '11111111-1111-4111-8111-111111111111',
              experiment_id: expId,
              project_id: projId,
              name: 'job-1',
              state: statusText,
              can_archive: false,
              dataset_version_ids: [],
              dataset_version_labels: [],
              submitted_at: '2026-12-25T10:00:00Z',
              state_changed_at: '2026-12-25T10:05:00Z',
            },
          ],
          total: 1,
          currentPage: 1,
          pageSize: 200,
          maxPage: 1,
        },
      }
    })

    let catalog!: ReturnType<typeof useExperimentCatalog>
    const Harness = defineComponent({
      setup() {
        catalog = useExperimentCatalog({
          experimentId: ref(expId),
          canReadJobs: ref(true),
          selectedJobIds: ref([]),
          onReset,
          onLoaded,
        })
        return () => h('div')
      },
    })

    const wrapper = mount(Harness, {
      global: {
        provide: {
          httpClient: { get },
          pluginSDK: { pluginId: 'training-core' },
        },
      },
    })
    await catalog.load(false)
    await flushPromises()
    expect(catalog.exp.value?.running_job_count).toBe(1)
    expect(catalog.jobs.value[0]?.state).toBe('running')
    const resetsAfterInit = onReset.mock.calls.length

    statusText = 'completed'
    runningCount = 0
    const bgPromise = catalog.load(true)
    // 后台刷新期间不应清空已有数据或置 loading=true
    expect(catalog.loading.value).toBe(false)
    expect(catalog.exp.value?.id).toBe(expId)
    expect(catalog.jobs.value.length).toBe(1)
    await bgPromise
    await flushPromises()

    expect(onReset.mock.calls.length).toBe(resetsAfterInit)
    expect(catalog.exp.value?.running_job_count).toBe(0)
    expect(catalog.jobs.value[0]?.state).toBe('completed')
    wrapper.unmount()
  })

  it('useProjectActivityPage 静默后台刷新不清空列表且瞬态失败保留旧数据', async () => {
    const projId = '23631d4c-9a31-4891-ae51-71f553b22afa'
    let failNext = false
    let itemName = 'exp-v1'
    const get = vi.fn(async () => {
      if (failNext) throw new Error('transient network error')
      return {
        status: 1,
        data: {
          list: [{ id: 'eaf33119-b775-4617-b4de-9a2e939059db', name: itemName }],
          total: 1,
          currentPage: 1,
          pageSize: 10,
          maxPage: 1,
        },
      }
    })

    let activity!: ReturnType<typeof useProjectActivityPage<{ id: string; name: string }>>
    const Harness = defineComponent({
      setup() {
        activity = useProjectActivityPage<{ id: string; name: string }>({
          projectId: ref(projId),
          permitted: ref(true),
          endpoint: () => '/api/plugins/training-core/experiments?page=1',
          parseItem: (v) => v as { id: string; name: string },
        })
        return () => h('div')
      },
    })

    const wrapper = mount(Harness, {
      global: {
        provide: {
          httpClient: { get },
          pluginSDK: { pluginId: 'training-core' },
        },
      },
    })
    await activity.load(1, 10, '', false, false)
    await flushPromises()
    expect(activity.items.value[0]?.name).toBe('exp-v1')

    // 后台刷新成功更新，期间不置 loading 且不清空 items
    itemName = 'exp-v2'
    const bgPromise = activity.load(1, 10, '', false, true)
    expect(activity.loading.value).toBe(false)
    expect(activity.items.value.length).toBe(1)
    await bgPromise
    await flushPromises()
    expect(activity.items.value[0]?.name).toBe('exp-v2')

    // 后台刷新瞬态失败时保留旧数据
    failNext = true
    await activity.load(1, 10, '', false, true)
    await flushPromises()
    expect(activity.items.value[0]?.name).toBe('exp-v2')
    expect(activity.readState.value).toBe('available')
    wrapper.unmount()
  })
})
