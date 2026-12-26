import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import TrainingJobDetail from '@plugin/TrainingJobDetail.vue'
import zh from '@plugin/i18n/zh-CN.json'

const jobId = 'f0050000-0000-4000-8000-000000000001'
const otherId = 'f0050000-0000-4000-8000-000000000002'
const timestamp = '2026-12-25T04:02:17+08:00'
const slot = { template: '<div><slot /><slot name="title" /><slot name="append" /></div>' }
const stubs = {
  ...Object.fromEntries('VContainer VTabs VTab VWindow VWindowItem VCard VCardTitle VCardText VCardActions VRow VCol VForm VAlert'.split(' ').map(name => [name, slot])),
  VBtn: { props: ['disabled'], emits: ['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' },
  VTable: { template: '<table><slot /></table>' }, VChip: slot,
  VPagination: { props: ['modelValue', 'length'], emits: ['update:modelValue'], template: '<div><button @click="$emit(\'update:modelValue\',modelValue+1)">next</button></div>' },
  VProgressLinear: true, VSkeletonLoader: true, VIcon: true, VDivider: true, VDialog: true, VSpacer: true, VTextField: true, VSelect: true,
  JobDetailHeader: true, JobLifecycleRail: true, JobStateBadge: true, LogTail: true, UserIdentity: true, JobArtifactsTable: true, JobCheckpointsTable: true, JobResourceCharts: true, RunMetricPanel: true, JobMetricPanel: true,
}

function translate(key: string, params?: Record<string, string | number>): string {
  const value = key.split('.').reduce<unknown>((obj, part) => obj && typeof obj === 'object'
    ? (obj as Record<string, unknown>)[part] : undefined, zh)
  return (typeof value === 'string' ? value : key).replace(/\{([^}]+)\}/g, (_, part) => String(params?.[part] ?? ''))
}

function row(type: string, id: string, extra: Record<string, unknown> = {}) {
  return { phase: type, label: type, event_type: type, status: 'completed', started_at: timestamp,
    ended_at: timestamp, duration_seconds: 0, actor: '', error_code: '', error_summary: '', audit_event_id: id, ...extra }
}
const technical = ['training.job.reliable_log.committed', 'training.job.guarded_artifact.write_intent',
  'training.job.guarded_platform_log.committed', 'training.job.guarded_platform_log.write_intent',
  'training.job.guarded_archive.write_intent', 'runner.exec.log_chunk']
const core = [
  row('', '', { phase: 'submit', label: '任务提交' }),
  row('training.job.dispatch_committed.v3', 'dispatch'),
  row('training.observed.runner.exec.state_changed', 'start1', { label: '运行事件', status: 'running' }),
  row('training.observed.runner.cleanup.failed', 'failure1', { status: 'error', error_summary: 'First attempt failed' }),
  row('training.job.dispatch_ledger.v1', 'compensating', { label: '派发资源回收中', status: 'running' }),
  row('training.observed.runner.exec.state_changed', 'start2', { label: '运行事件', status: 'running' }),
  row('training.job.settled', 'settle'),
]
const job = (id: string) => ({ id, project_id: 'p1', experiment_id: 'e1', submitted_by_user_id: 1, state: 'completed', entrypoint: 'train.py', gpu_request: { count: 1, kind: 'gpu' }, priority: 0, max_runtime_seconds: 3600 })
const envelope = (data: unknown) => ({ status: 1, data })
const wrappers: ReturnType<typeof mount>[] = []
afterEach(() => { for (const wrapper of wrappers.splice(0)) wrapper.unmount(); vi.useRealTimers() })

async function render(get: ReturnType<typeof vi.fn>) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) }] })
  await router.push({ path: '/plugins/training-core/jobs/' + jobId, query: { tab: 'timeline' } })
  await router.isReady()
  const wrapper = mount(TrainingJobDetail, {
    global: { plugins: [router], stubs, provide: { pluginSDK: { i18n: translate }, httpClient: { get }, pluginFrontendHost: { hasPermission: () => false, notify: vi.fn() } } },
  })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}
function responseBase(url: string) {
  if (url.endsWith('/jobs/' + jobId)) return envelope(job(jobId))
  if (url.endsWith('/jobs/' + otherId)) return envelope(job(otherId))
  return envelope({ list: [] })
}

describe('任务诊断阶段记录', () => {
  it('终态默认只呈核心、无定时刷新；技术详情按需分页并保留异常证据', async () => {
    vi.useFakeTimers()
    const get = vi.fn(async (url: string) => {
      const q = new URL(url, 'https://fixture.invalid').searchParams
      if (url.includes('/timeline')) {
        if (q.get('view') === 'events') {
          const page = Number(q.get('page'))
          return envelope({ job_id: jobId, events: Array.from({ length: page === 1 ? 50 : 2 }, (_, n) =>
            row(technical[n % technical.length]!, String(page * 100 + n), { status: n === 1 ? 'recorded' : n === 2 ? 'pending' : 'completed' })), page, limit: 50, total: 52, has_more: page === 1 })
        }
        return envelope({ job_id: jobId, timeline: [...core, row(technical[0]!, 'actual-error', { status: 'error', error_summary: 'write failure' })], diagnostics: [], observability: { technical_event_count: 52 }, timeline_page: 1, timeline_limit: 100, timeline_total: 6, timeline_has_more: false })
      }
      return responseBase(url)
    })
    const { wrapper } = await render(get)
    const table = wrapper.get('[data-test="job-stage-history"]')
    expect(table.findAll('tbody tr')).toHaveLength(8)
    expect(table.findAll('thead th')).toHaveLength(4)
    expect(table.text()).toContain('派发已确认')
    expect(table.text()).toContain('First attempt failed')
    expect(table.text()).toContain('派发资源回收中')
    expect(table.text()).toContain('write failure')
    expect(table.text().match(/运行环境状态变更/g)).toHaveLength(2)
    expect(table.text()).toMatch(/\d{2}:\d{2}:17/)
    expect(table.text()).not.toContain('—')
    expect(get.mock.calls.filter(([url]) => url.includes('view=events'))).toHaveLength(0)
    const calls = get.mock.calls.length
    await vi.advanceTimersByTimeAsync(30000)
    await flushPromises()
    expect(get.mock.calls.length).toBe(calls)
    await wrapper.get('[data-test="job-technical-events-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="job-technical-events"]').findAll('tbody tr')).toHaveLength(50)
    expect(wrapper.get('[data-test="job-technical-events"]').text()).toContain('训练日志已保存')
    expect(wrapper.get('[data-test="job-technical-events"]').text()).toContain('已记录')
    expect(wrapper.get('[data-test="job-technical-events"]').text()).toContain('待处理')
    expect(wrapper.get('[data-test="job-technical-events"]').text()).not.toContain('运行事件')
    await wrapper.get('[data-test="job-technical-pagination"] button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="job-technical-events"]').findAll('tbody tr')).toHaveLength(2)
    expect(get.mock.calls.filter(([url]) => url.includes('view=events')).map(([url]) => new URL(url, 'https://fixture.invalid').searchParams.get('page'))).toEqual(['1', '2'])
  })

  it('旧服务精确折叠大量正常技术项而非按名称猜测，并保留未知异常和真实重试', async () => {
    const noisy = Array.from({ length: 404 }, (_, n) => row(technical[n % technical.length]!, 't' + n))
    const get = vi.fn(async (url: string) => url.includes('/timeline') ? envelope({ timeline: [...core, ...noisy, row('training.unknown.failed', 'x', { status: 'error', error_summary: 'actual unknown failure' })], diagnostics: [] }) : responseBase(url))
    const { wrapper } = await render(get)
    expect(wrapper.get('[data-test="job-stage-history"]').findAll('tbody tr')).toHaveLength(8)
    expect(wrapper.get('[data-test="job-stage-history"]').text()).toContain('actual unknown failure')
    expect(wrapper.get('[data-test="job-stage-history"]').text()).toContain('异常事件')
    await wrapper.get('[data-test="job-technical-events-toggle"]').trigger('click')
    expect(wrapper.get('[data-test="job-technical-events"]').findAll('tbody tr')).toHaveLength(50)
    expect(get.mock.calls.some(([url]) => url.includes('view=events'))).toBe(false)
  })

  it('较早核心页按需加载、基线去重，切任务取消旧明细请求', async () => {
    let finish!: (value: unknown) => void
    const pending = new Promise(resolve => { finish = resolve })
    const get = vi.fn(async (url: string) => {
      const q = new URL(url, 'https://fixture.invalid').searchParams
      if (url.includes('/timeline')) {
        if (url.includes(otherId)) return envelope({ job_id: otherId, timeline: [row('training.job.settled', 'other')], diagnostics: [], observability: { technical_event_count: 0 } })
        if (q.get('view') === 'events') return pending
        if (q.get('view') === 'timeline') return envelope({ job_id: jobId, timeline: [core[0], row('training.job.state_changed', 'older', { label: '状态更新：排队中' })], diagnostics: [], timeline_page: 2, timeline_limit: 100, timeline_has_more: false })
        return envelope({ job_id: jobId, timeline: core, diagnostics: [], observability: { technical_event_count: 1 }, timeline_page: 1, timeline_limit: 100, timeline_has_more: true })
      }
      return responseBase(url)
    })
    const { wrapper, router } = await render(get)
    await wrapper.findAll('button').find(btn => btn.text() === '加载更早阶段')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="job-stage-history"]').findAll('tbody tr')).toHaveLength(8)
    expect(wrapper.findAll('button').some(btn => btn.text() === '加载更早阶段')).toBe(false)
    await wrapper.get('[data-test="job-technical-events-toggle"]').trigger('click')
    await flushPromises()
    await router.push({ path: '/plugins/training-core/jobs/' + otherId, query: { tab: 'timeline' } })
    await flushPromises()
    finish(envelope({ job_id: jobId, events: [row(technical[0]!, 'old')], page: 1, limit: 50, total: 1, has_more: false }))
    await flushPromises()
    expect(wrapper.get('[data-test="job-stage-history"]').findAll('tbody tr')).toHaveLength(1)
    expect(wrapper.find('[data-test="job-technical-events"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="job-technical-events-toggle"]').exists()).toBe(false)
  })
})
