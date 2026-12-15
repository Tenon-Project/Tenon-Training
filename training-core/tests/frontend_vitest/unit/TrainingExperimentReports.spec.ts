import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import zhCN from '../../../frontend/i18n/zh-CN.json'

function translate(key: string, params?: Record<string, string | number>): string {
  let value: unknown = zhCN
  for (const part of key.split('.')) {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return key
    value = (value as Record<string, unknown>)[part]
  }
  if (typeof value !== 'string') return key
  return value.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name: string) => params?.[name] === undefined ? match : String(params[name]))
}

// 路由 query 以可替换变量模拟（mock 工厂在调用时才读取，避免 hoisting TDZ 问题）。
let mockRouteQuery: Record<string, string> = {}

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
      return { back: vi.fn(), push: vi.fn(async (target: {query: Record<string, string>; hash?: string}) => {
        route.query = target.query
        route.hash = target.hash ?? ''
      }) }
    },
  }
})

import TrainingExperimentReports from '../../../frontend/TrainingExperimentReports.vue'
import ExperimentReportsPanel from '../../../frontend/components/ExperimentReportsPanel.vue'

const stubs = {
  VAlert: { template: '<aside class="alert"><slot /><slot name="append" /></aside>' },
  VBtn: {
    inheritAttrs: false,
    props: ['loading', 'disabled'],
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" :disabled="loading || disabled" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: { template: '<div class="data-table"><slot name="no-data" /></div>' },
  VDialog: { template: '<div class="dialog"><slot /></div>' },
  VChip: { template: '<span><slot /></span>' },
  VIcon: { template: '<i />' },
  VList: { template: '<ul><slot /></ul>' },
  VListItem: { template: '<li><slot /></li>' },
  VListItemSubtitle: { template: '<small><slot /></small>' },
  VListItemTitle: { template: '<strong><slot /></strong>' },
  VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VPagination: {
    props: ['modelValue', 'length'],
    emits: ['update:modelValue'],
    template: `<button class="archive-next" @click="$emit('update:modelValue', 2)">{{ modelValue }}/{{ length }}</button>`,
  },
  VProgressLinear: { template: '<div class="progress" />' },
  VSelect: { props: ['items'], template: '<select><option v-for="item in items" :key="item.value">{{ item.title }}</option></select>' },
  VSpacer: { template: '<span />' },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'label', 'type', 'errorMessages'],
    emits: ['update:modelValue'],
    template: '<label><input :aria-label="label" :type="type || \'text\'" :value="modelValue" @input="$emit(\'update:modelValue\', type === \'number\' ? $event.target.valueAsNumber : $event.target.value)" /><span>{{ errorMessages?.join(\', \') }}</span></label>',
  },
}

function report(overrides: Record<string, unknown> = {}) {
  return {
    id: 'report-1',
    project_id: 'project-1',
    experiment_id: 'experiment-1',
    title: '视觉验收报告',
    format: 'markdown',
    snapshot: { title: '视觉验收报告', markdown: '# 训练结果\n\n验证集准确率达到 0.91。' },
    size_bytes: 128,
    created_by_user_id: 1,
    created_at: '2026-08-24T08:00:00Z',
    updated_at: '2026-08-24T08:00:00Z',
    ...overrides,
  }
}

function archive() {
  return {
    id: 'archive-1',
    project_id: 'project-1',
    experiment_id: 'experiment-1',
    job_id: 'job-1',
    bundle_object_key: 'training/archive-1.tar.zst',
    bundle_size_bytes: 256,
    bundle_sha256: 'a'.repeat(64),
    summary_json: { status: 'completed' },
    archived_at: '2026-08-24T08:00:00Z',
  }
}

function mountReports(get: ReturnType<typeof vi.fn>, canWrite = false, post = vi.fn()) {
  async function getCatalogAware(url: string): Promise<unknown> {
    const response: unknown = await get(url)
    if (!url.includes('view=catalog')) return response
    function catalog(value: unknown): unknown {
      if (!Array.isArray(value)) return value
      const list = value.map(item => {
        if (typeof item !== 'object' || item === null || Array.isArray(item)) return item
        const { snapshot, object_key, ...summary } = item as Record<string, unknown>
        return summary
      })
      return { list, total: list.length, page: 1, page_size: 200 }
    }
    if (typeof response === 'object' && response !== null && !Array.isArray(response)) {
      const envelope = response as Record<string, unknown>
      if (envelope.status === 1) return { ...envelope, data: catalog(envelope.data) }
    }
    return catalog(response)
  }
  return mount(TrainingExperimentReports, {
    props: { projectId: 'project-1' },
    global: {
      provide: {
        pluginSDK: { i18n: translate },
        httpClient: { get: getCatalogAware, post },
        pluginFrontendHost: { notify: vi.fn(), hasPermission: vi.fn(() => canWrite) },
      },
      stubs,
    },
  })
}

describe('TrainingExperimentReports', () => {
  it('scopes comparison options to the experiment and clears them when tracking access changes', async () => {
    const row = { id: 'r1', name: 'Run 1', status: 'completed', framework: 'torch', experiment_id: 'exp1' }
    const get = vi.fn()
      .mockResolvedValueOnce({ list: [], total: 0, page: 1, page_size: 200 })
      .mockResolvedValueOnce({ list: [row, { ...row, id: 'r2', experiment_id: 'exp2' }], maxPage: 2 })
    const wrapper = mount(ExperimentReportsPanel, {
      props: { projectId: 'p1', experimentId: 'exp1', experimentName: 'Trial', active: true, canWrite: true, canReadTracking: true },
      global: { provide: { pluginSDK: { i18n: translate }, httpClient: { get }, pluginFrontendHost: { notify: vi.fn() } }, stubs },
    })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '生成报告')!.trigger('click')
    await flushPromises()
    expect(get.mock.calls.at(-1)?.[0]).toContain('experiment_id=exp1')
    expect(wrapper.findAll('option').map(option => option.text())).toEqual(['Run 1'])
    expect(wrapper.find('[data-test="report-load-runs"]').exists()).toBe(true)
    await wrapper.setProps({ canReadTracking: false })
    expect(wrapper.findAll('option')).toHaveLength(0)
    expect(wrapper.find('[data-test="report-load-runs"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not request a report outside the authorized list and explains the fallback', async () => {
    mockRouteQuery = { reportId: 'foreign-report' }
    const get = vi.fn((url: string) => Promise.resolve(url.includes('/reports?') ? [report()]
      : url.endsWith('/report-1') ? report() : { list: [] }))
    try {
      const wrapper = mountReports(get)
      await flushPromises()
      expect(wrapper.text()).toContain('所选报告不在当前可见列表中。')
      expect(get.mock.calls.some(([url]) => url.includes('foreign-report'))).toBe(false)
      wrapper.unmount()
    } finally { mockRouteQuery = {} }
  })
  it('restores the requested report rather than always opening the newest report', async () => {
    mockRouteQuery = { reportId: 'report-2' }
    const selected = report({ id: 'report-2', title: 'Older report', snapshot: { title: 'Older report', markdown: '# Older report' } })
    const get = vi.fn((url: string) => Promise.resolve(url.includes('/reports?') ? [report(), selected]
      : url.endsWith('/report-2') ? selected : { list: [] }))
    try {
      const wrapper = mountReports(get)
      await flushPromises()
      expect(wrapper.find('.report-document__markdown').text()).toBe('# Older report')
      expect(get.mock.calls.some(([url]) => url.endsWith('/report-1'))).toBe(false)
      wrapper.unmount()
    } finally { mockRouteQuery = {} }
  })

  it('discards slow report details after the user selects a different report', async () => {
    let resolvePrevious!: (value: unknown) => void
    const selected = report({ id: 'report-2', title: 'Current report', snapshot: { title: 'Current report', markdown: '# Current report' } })
    const get = vi.fn((url: string) => {
      if (url.includes('/reports?')) return Promise.resolve([report(), selected])
      if (url.endsWith('/report-1')) return new Promise(resolve => { resolvePrevious = resolve })
      if (url.endsWith('/report-2')) return Promise.resolve(selected)
      return Promise.resolve({ list: [] })
    })
    const wrapper = mountReports(get)
    await flushPromises()
    await wrapper.findAll('li').find(item => item.text().includes('Current report'))!.trigger('click')
    await flushPromises()
    resolvePrevious(report())
    await flushPromises()
    expect(wrapper.find('.report-document__markdown').text()).toBe('# Current report')
    wrapper.unmount()
  })
  it('reuses the generation idempotency key after a failed request and changes it with the payload', async () => {
    const get = vi.fn((url: string) => Promise.resolve({ status: 1, data: url.includes('/tracking/runs') ? { list: [] } : [] }))
    const post = vi.fn().mockRejectedValue(new Error('Connection interrupted'))
    const wrapper = mountReports(get, true, post)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '生成报告')!.trigger('click')
    await wrapper.find('input[aria-label="报告标题"]').setValue('Ablation report')
    const confirm = () => wrapper.findAll('button').find(button => button.text() === '确认')!
    await confirm().trigger('click')
    await flushPromises()
    await confirm().trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    expect(post.mock.calls[0][2].headers['Idempotency-Key']).toBe(post.mock.calls[1][2].headers['Idempotency-Key'])
    await wrapper.find('input[aria-label="报告标题"]').setValue('Changed report')
    await confirm().trigger('click')
    await flushPromises()
    expect(post.mock.calls[2][2].headers['Idempotency-Key']).not.toBe(post.mock.calls[1][2].headers['Idempotency-Key'])
  })

  it.each(['0', '201', '1.5'])('rejects invalid curve point counts before submission: %s', async value => {
    const get = vi.fn().mockResolvedValue({ status: 1, data: [] })
    const post = vi.fn()
    const wrapper = mountReports(get, true, post)
    await flushPromises()
    await wrapper.find('input[aria-label="报告标题"]').setValue('Ablation report')
    await wrapper.find('input[aria-label="每条曲线最大点数"]').setValue(value)
    await flushPromises()
    expect(wrapper.findAll('button').find(button => button.text() === '确认')!.attributes('disabled')).toBeDefined()
    expect(post).not.toHaveBeenCalled()
  })
  it('does not turn an invalid report response into an empty state', async () => {
    const get = vi.fn().mockResolvedValue(null)
    const wrapper = mountReports(get)

    await flushPromises()

    expect(wrapper.find('.alert').text()).toContain('无法加载实验报告，请稍后重试')
    expect(wrapper.text()).not.toContain('暂无报告')
  })

  it('keeps a valid report reachable from the mobile card flow', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([report()])
      .mockResolvedValueOnce(report())
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [] })
    const wrapper = mountReports(get)

    await flushPromises()

    expect(wrapper.find('.training-reports__sidebar').text()).toContain('视觉验收报告')
    expect(wrapper.find('.report-document__markdown').text()).toContain('验证集准确率达到 0.91')
    expect(wrapper.text()).toContain('导出 Markdown')
    expect(wrapper.find('.report-document__toolbar').exists()).toBe(false)
    expect(wrapper.findAll('.report-document__toolbar-button')).toHaveLength(0)
    // 缺陷⑤ 回归：列表请求恒带后端上限 limit=200，超过默认 50 条的项目才能列全。
    expect(get.mock.calls[0][0]).toContain('limit=200')
  })

  it('loads the report list with a normalized experiment_id from the route query', async () => {
    // 路由 query 携带无连字符实验 UUID：trainingEndpoints.queryString 仅对 *_id 参数
    // 归一为标准连字符形态，断言列表 URL 同时带 limit=200 与归一后的 experiment_id。
    const rawExperimentId = '0123456789abcdef0123456789abcdef'
    const normalizedExperimentId = '01234567-89ab-cdef-0123-456789abcdef'
    mockRouteQuery = { experiment_id: rawExperimentId }
    const get = vi.fn()
      .mockResolvedValueOnce([report()])
      .mockResolvedValueOnce(report())
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [] })
    try {
      mountReports(get)
      await flushPromises()

      const listUrl = get.mock.calls[0][0] as string
      expect(listUrl).toContain('limit=200')
      expect(listUrl).toContain(`experiment_id=${normalizedExperimentId}`)
      expect(listUrl).not.toContain(`experiment_id=${rawExperimentId}`)
      expect(get.mock.calls.find(([url]) => url.includes('/tracking/runs'))?.[0]).toContain(`experiment_id=${normalizedExperimentId}`)
    } finally {
      mockRouteQuery = {}
    }
  })

  it('renders a retryable error for an invalid report detail response', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([report()])
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [] })
    const wrapper = mountReports(get)

    await flushPromises()
    expect(wrapper.find('.alert').text()).toContain('无法加载报告内容，请重试')
    expect(wrapper.text()).not.toContain('验证集准确率达到 0.91')
  })

  it('does not turn an invalid archive wrapper into an empty state', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce(null)
    const wrapper = mountReports(get)

    await flushPromises()

    expect(wrapper.find('.alert').text()).toContain('无法加载实验归档，请稍后重试')
    expect(wrapper.text()).not.toContain('暂无实验归档')
  })

  it('rejects details from another project', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [archive()] })
      .mockResolvedValueOnce({ ...archive(), project_id: 'project-2' })
    const wrapper = mountReports(get)
    await flushPromises()
    await wrapper.get('.training-reports__archive-item').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('无法加载归档详情')
  })

  it('preserves run options on failed pagination and deduplicates retries', async () => {
    const row = { id: 'r1', name: 'Run 1', status: 'completed', framework: 'torch' }
    const get = vi.fn()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce({ list: [row], maxPage: 2 })
      .mockResolvedValueOnce({ list: [] })
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ list: [row, { ...row, id: 'r2', name: 'Run 2' }], maxPage: 2 })
    const wrapper = mountReports(get, true)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '生成报告')!.trigger('click')
    const more = '[data-test="report-load-runs"]'
    await wrapper.get(more).trigger('click')
    await flushPromises()
    expect(wrapper.findAll('option').map(el => el.text())).toEqual(['Run 1'])
    await wrapper.get(more).trigger('click')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(expect.stringContaining('offset=200'))
    expect(wrapper.findAll('option').map(el => el.text())).toEqual(['Run 1', 'Run 2'])
    expect(wrapper.find(more).exists()).toBe(false)
    wrapper.unmount()
  })

  it('loads older archives and returns to the last page if the list shrinks', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [archive()], currentPage: 1, maxPage: 2 })
      .mockResolvedValueOnce({ list: [{ ...archive(), bundle_size_bytes: 512 }], currentPage: 2, maxPage: 2 })
      .mockResolvedValueOnce({ list: [], currentPage: 1, maxPage: 1 })
      .mockResolvedValueOnce({ list: [archive()], currentPage: 1, maxPage: 1 })
    const wrapper = mountReports(get)
    await flushPromises()
    await wrapper.get('.archive-next').trigger('click')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(expect.stringContaining('archives?page=2&pageSize=50'))
    expect(wrapper.get('.training-reports__archive-item').text()).toContain('512 B')
    await wrapper.get('.archive-next').trigger('click')
    await flushPromises()
    expect(wrapper.find('.archive-next').exists()).toBe(false)
    expect(wrapper.get('.training-reports__archive-item').text()).toContain('256 B')
    wrapper.unmount()
  })

  it('rejects archive summaries from a different project', async () => {
    const get = vi.fn().mockResolvedValueOnce([]).mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [{ ...archive(), project_id: 'project-2' }] })
    const wrapper = mountReports(get)
    await flushPromises()
    expect(wrapper.find('.training-reports__archive-item').exists()).toBe(false)
    expect(wrapper.text()).toContain('无法加载实验归档')
    wrapper.unmount()
  })

  it('renders archive data only from the typed list payload', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce({ list: [] })
      .mockResolvedValueOnce({ list: [archive()] })
    const wrapper = mountReports(get)

    await flushPromises()

    expect(wrapper.find('.training-reports__empty-archive').text()).toContain('256 B')
    expect(wrapper.text()).not.toContain('training/archive-1.tar.zst')
  })
})
