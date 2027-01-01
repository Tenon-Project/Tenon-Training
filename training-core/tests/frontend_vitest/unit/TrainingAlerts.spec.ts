import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingAlerts from '@plugin/TrainingAlerts.vue'

interface Deferred<TValue> {
  promise: Promise<TValue>
  resolve: (value: TValue) => void
}

function deferred<TValue>(): Deferred<TValue> {
  let resolve!: (value: TValue) => void
  const promise = new Promise<TValue>((resolvePromise) => {
    resolve = resolvePromise
  })
  return { promise, resolve }
}

const stubs = {
  VAlert: { template: '<aside class="alert"><slot /><slot name="append" /></aside>' },
  VBtn: {
    emits: ['click'],
    template: '<button type="button" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardText: { template: '<div><slot /></div>' },
  VChip: { template: '<span><slot /></span>' },
  VContainer: { template: '<main><slot /></main>' },
  VIcon: { template: '<i><slot /></i>' },
  VPagination: { template: '<nav><slot /></nav>' },
  VProgressLinear: { template: '<div class="progress" />' },
  VSkeletonLoader: { template: '<div class="skeleton" />' },
  VSelect: { name: 'VSelect', props: ['modelValue', 'label', 'placeholder', 'multiple'], emits: ['update:modelValue'], template: '<select :aria-label="label || placeholder" :data-label="label" :multiple="multiple" />' },
  VTextField: {
    props: ['modelValue'],
    emits: ['update:modelValue', 'keydown', 'click:clear'],
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
}

const defaultSummary = { status: 1, data: { active: 0, resolved: 0, error: 0, total: 0 } }

async function mountAlerts(
  get: ReturnType<typeof vi.fn>,
  canManage = false,
  post: ReturnType<typeof vi.fn> = vi.fn(),
  confirm: ReturnType<typeof vi.fn> = vi.fn().mockResolvedValue(true),
) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', component: defineComponent({ template: '<div />' }) }, { path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) }],
  })
  await router.push('/')
  await router.isReady()

  const httpGet = vi.fn(async (url: string) => {
    const response = await get(url)
    if (String(url).endsWith('/alerts/summary') && response === undefined) return defaultSummary
    return response
  })

  return mount(TrainingAlerts, {
    global: {
      plugins: [router],
      provide: {
        httpClient: { get: httpGet, post },
        pluginFrontendHost: {
          notify: vi.fn(),
          confirm,
          hasPermission: vi.fn(() => canManage),
        },
      },
      stubs,
    },
  })
}

describe('TrainingAlerts', () => {
  it('does not render the legacy project-selection message while accessible projects are loading', async () => {
    const projects = deferred<unknown>()
    const get = vi.fn()
      .mockImplementationOnce(() => projects.promise)
      .mockResolvedValueOnce({ status: 1, data: { list: [], total: 0, currentPage: 1, maxPage: 0 } })
    const wrapper = await mountAlerts(get)

    await flushPromises()

    expect(get).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).not.toContain('请选择一个项目查看告警。')
    expect(wrapper.text()).not.toContain('暂无可访问训练项目')

    projects.resolve({
      status: 1,
      data: { list: [{ id: 'project-1', name: '训练项目' }], currentPage: 1, maxPage: 1 },
    })
    await flushPromises()
    await flushPromises()

    expect(get).toHaveBeenCalledTimes(3)
    expect(wrapper.text()).toContain('暂无告警记录')
    expect(wrapper.text()).not.toContain('请选择一个项目查看告警。')
  })

  it('shows a stable no-project state only after an empty project result is known', async () => {
    const get = vi.fn().mockResolvedValue({ status: 1, data: { list: [], currentPage: 1, maxPage: 0 } })
    const wrapper = await mountAlerts(get)

    await flushPromises()

    expect(get).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('暂无可访问训练项目')
    expect(wrapper.text()).not.toContain('请选择一个项目查看告警。')
  })

  it('shows a retryable error when accessible projects cannot be loaded', async () => {
    const get = vi.fn().mockRejectedValue(new Error('offline'))
    const wrapper = await mountAlerts(get)

    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toContain('无法加载可访问项目。请重试。')
  })

  it('does not turn an empty project response into a no-project state', async () => {
    const get = vi.fn().mockResolvedValue(null)
    const wrapper = await mountAlerts(get)

    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toContain('无法加载可访问项目。请重试。')
    expect(wrapper.text()).not.toContain('暂无可访问训练项目')
  })

  it('does not turn an empty alert response into a no-alert state', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ status: 1, data: { list: [{ id: 'project-1', name: '训练项目' }], currentPage: 1, maxPage: 1 } })
      .mockResolvedValueOnce(null)
    const wrapper = await mountAlerts(get)

    await flushPromises()
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toContain('告警加载失败，请稍后重试。')
    expect(wrapper.text()).not.toContain('暂无告警记录')
  })

  it('selects the first real alert and keeps raw internal identifiers out of the detail panel', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({
        status: 1,
        data: { list: [{ id: 'project-1', name: '训练项目' }], currentPage: 1, maxPage: 1 },
      })
      .mockResolvedValueOnce({
        status: 1,
        data: {
          list: [{
            id: 'alert-1',
            project_id: 'project-1',
            can_resolve: true,
            entity_id: 'internal-entity-id',
            job_id: 'internal-job-id',
            alert_type: 'job.failed',
            title: '训练任务失败',
            content: '镜像拉取失败。',
            level: 'error',
            status: 'active',
            first_seen_at: '2026-08-18T08:00:00Z',
            last_seen_at: '2026-08-18T08:05:00Z',
          }],
          total: 1,
        },
      })
    const wrapper = await mountAlerts(get)

    await flushPromises()
    await flushPromises()

    expect(wrapper.text()).toContain('训练任务失败')
    expect(wrapper.text()).toContain('镜像拉取失败。')
    expect(wrapper.find('.training-alerts__mobile-list').exists()).toBe(true)
    expect(wrapper.get('#training-alert-mobile-detail-alert-1').text()).toContain('镜像拉取失败。')
    expect(wrapper.text()).not.toContain('internal-entity-id')
    expect(wrapper.text()).not.toContain('internal-job-id')
    expect(wrapper.text()).not.toContain('手动解决')
  })

  it('keeps a localized inline error when manual resolve fails', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({
        status: 1,
        data: { list: [{ id: 'project-1', name: '训练项目' }], currentPage: 1, maxPage: 1 },
      })
      .mockResolvedValueOnce({
        status: 1,
        data: {
          list: [{
            id: 'alert-1',
            project_id: 'project-1',
            can_resolve: true,
            alert_type: 'job.failed',
            title: '训练任务失败',
            content: '镜像拉取失败。',
            level: 'error',
            status: 'active',
            first_seen_at: '2026-08-18T08:00:00Z',
            last_seen_at: '2026-08-18T08:05:00Z',
          }],
          total: 1,
        },
      })
    const post = vi.fn().mockRejectedValue(new Error('offline'))
    const confirm = vi.fn().mockResolvedValue(true)
    const wrapper = await mountAlerts(get, true, post, confirm)

    await flushPromises()
    await flushPromises()

    const resolveButton = wrapper.findAll('button').find((button) => button.text().includes('手动解决'))
    expect(resolveButton).toBeDefined()
    await resolveButton!.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.alert').text()).toContain('告警解决失败，请重试。')
  })

  it('refreshes the project summary after a successful manual resolve', async () => {
    let listCalls = 0
    let summaryCalls = 0
    const activeAlert = {
      id: 'alert-1',
            project_id: 'project-1',
            can_resolve: true,
      alert_type: 'job.failed',
      title: '训练任务失败',
      content: '镜像拉取失败。',
      level: 'error',
      status: 'active',
      first_seen_at: '2026-08-18T08:00:00Z',
      last_seen_at: '2026-08-18T08:05:00Z',
    }
    const get = vi.fn((url: string) => {
      if (url.endsWith('/projects')) return { status: 1, data: { list: [{ id: 'project-1', name: '训练项目' }], currentPage: 1, maxPage: 1 } }
      if (url.endsWith('/alerts/summary')) {
        summaryCalls += 1
        return {
          status: 1,
          data: summaryCalls === 1
            ? { active: 1, resolved: 0, error: 1, total: 1 }
            : { active: 0, resolved: 1, error: 1, total: 1 },
        }
      }
      listCalls += 1
      return {
        status: 1,
        data: {
          list: [{ ...activeAlert, status: listCalls === 1 ? 'active' : 'resolved' }],
          total: 1,
        },
      }
    })
    const wrapper = await mountAlerts(get, true, vi.fn().mockResolvedValue({ status: 1, data: { ...activeAlert, status: 'resolved' } }))

    await flushPromises()
    await flushPromises()

    const resolveButton = wrapper.findAll('button').find((button) => button.text().includes('手动解决'))
    expect(resolveButton).toBeDefined()
    await resolveButton!.trigger('click')
    await flushPromises()
    await flushPromises()

    expect(summaryCalls).toBe(2)
    expect(wrapper.text()).toContain('已解决')
  })

  it('loads real summary counts separately from the current alert page', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ status: 1, data: { list: [{ id: 'project-1', name: '训练项目' }], currentPage: 1, maxPage: 1 } })
      .mockResolvedValueOnce({ status: 1, data: { list: [], total: 0, currentPage: 1, maxPage: 0 } })
      .mockResolvedValueOnce({ status: 1, data: { active: 2, resolved: 5, error: 1, total: 7 } })
    const wrapper = await mountAlerts(get)

    await flushPromises()
    await flushPromises()

    expect(get.mock.calls.some(([url]) => String(url).endsWith('/alerts/summary'))).toBe(true)
    expect(wrapper.text()).toContain('活跃告警')
    expect(wrapper.text()).toContain('已解决')
    expect(wrapper.text()).toContain('错误级别')
    expect(wrapper.text()).toContain('7')
  })
  it('defaults to all projects, filters multiple projects, and links actual job names', async () => {
    const ids = ['p1', 'p2']
    const get = vi.fn((url: string) => {
      if (url.endsWith('/alerts/projects')) return { status: 1, data: { list: ids.map(id => ({ id, name: id })), currentPage: 1, maxPage: 1 } }
      if (url.includes('/alerts/summary')) return defaultSummary
      return { status: 1, data: { list: [{
        id: 'alert-1', project_id: 'p1', job_id: 'job-1', job_name: '真实任务名称',
        job_content: '运行失败。', title: '失败', alert_type: 'job.failed', status: 'active', level: 'error',
        content: '训练任务 旧名称（UUID：job-1）运行失败。',
      }], total: 1 } }
    })
    const wrapper = await mountAlerts(get)
    await flushPromises()
    expect(get.mock.calls.some(([url]) => url.includes('/alerts?page=') && !url.includes('project_ids='))).toBe(true)
    expect(wrapper.text()).not.toContain('UUID')
    expect(wrapper.get('a').attributes('href')).toBe('/plugins/training-core/jobs/job-1')
    expect(wrapper.get('a').text()).toBe('真实任务名称')
    expect(wrapper.findAll('select').map(element => element.attributes('data-label'))).toEqual(['项目', '全部状态', '全部级别', '全部类型'])
    const select = wrapper.findAllComponents({ name: 'VSelect' })[0]
    select.vm.$emit('update:modelValue', ids)
    await flushPromises()
    expect(get.mock.calls.some(([url]) => url.includes('project_ids=p1%2Cp2'))).toBe(true)
    select.vm.$emit('update:modelValue', [])
    await flushPromises()
    expect(get.mock.calls.at(-1)?.[0]).not.toContain('project_ids=')
  })

})
