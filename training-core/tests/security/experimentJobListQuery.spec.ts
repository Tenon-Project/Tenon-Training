import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import type { TrainingJobListItem } from '../../frontend/types/experimentDetail.ts'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import { parseExperimentJobPage } from '../../frontend/composables/experimentDetailParsers.ts'
import { parseExperimentJobListQuery, readExperimentSubmitterEmailMatches, useExperimentJobListQuery } from '../../frontend/composables/useExperimentJobListQuery.ts'

const pid = 'f0050000-0000-4000-8000-000000000001', eid = 'f0050000-0000-4000-8000-000000000002'
const rows = parseExperimentJobPage({ list: Array.from({ length: 12 }, (_, index) => ({ id: `f0050000-0000-4000-8000-${String(index + 10).padStart(12, '0')}`, project_id: pid, experiment_id: eid, entrypoint: `train-${index}.py`, state: 'failed', can_archive: false, dataset_version_ids: [], dataset_version_labels: [] })), maxPage: 1, currentPage: 1 }, eid, pid, 1).list
async function render(url: string, ready = true, contactSearch?: (query: string, signal: AbortSignal) => Promise<ReadonlySet<string>>, initialRows: TrainingJobListItem[] = rows) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/experiments/:id', component: { template: '<div />' } }] })
  await router.push(url); await router.isReady()
  const active = ref(true), available = ref(ready), jobs = ref(initialRows)
  let query!: ReturnType<typeof useExperimentJobListQuery>
  const wrapper = mount(defineComponent({ setup() { query = useExperimentJobListQuery({ jobs, active, ready: available, searchText: job => `${job.entrypoint} ${job.state}`, contactSearch }); return () => h('div') } }), { global: { plugins: [router] } })
  await flushPromises()
  return { query, router, active, available, jobs, wrapper }
}

describe('实验任务列表地址状态', () => {
  it('恢复搜索、页码与排序，搜索清空页码且保留其他query和hash', async () => {
    const ctx = await render('/experiments/a?tab=jobs&q=train&page=2&sortBy=entrypoint&sortDesc=true&source=project#jobs')
    expect(ctx.query.page.value).toBe(2); expect(ctx.query.filteredJobs.value).toHaveLength(12)
    expect(ctx.query.descending.value).toBe(true)
    ctx.query.search.value = 'train-11'; await flushPromises()
    expect(ctx.router.currentRoute.value.query).toEqual({ tab: 'jobs', q: 'train-11', sortBy: 'entrypoint', sortDesc: 'true', source: 'project' })
    expect(ctx.router.currentRoute.value.hash).toBe('#jobs')
    expect(ctx.query.filteredJobs.value).toHaveLength(1); expect(ctx.jobs.value).toHaveLength(12)
    ctx.query.search.value = null; await flushPromises()
    expect(ctx.router.currentRoute.value.query.q).toBeUndefined()
    ctx.wrapper.unmount()
  })
  it('分页前后退恢复，改排序回第一页，全部选项保留', async () => {
    const ctx = await render('/experiments/a?tab=jobs')
    ctx.query.change({ page: 2, pageSize: 10, sortBy: '', descending: false }); await flushPromises()
    expect(ctx.query.page.value).toBe(2)
    ctx.router.back(); await flushPromises(); expect(ctx.query.page.value).toBe(1)
    ctx.router.forward(); await flushPromises(); expect(ctx.query.page.value).toBe(2)
    ctx.query.change({ page: 2, pageSize: 10, sortBy: 'entrypoint', descending: false }); await flushPromises()
    expect(ctx.query.page.value).toBe(1)
    ctx.query.change({ page: 1, pageSize: -1, sortBy: 'entrypoint', descending: false }); await flushPromises()
    expect(ctx.query.pageSize.value).toBe(-1); expect(ctx.query.page.value).toBe(1)
    ctx.wrapper.unmount()
  })
  it('读取完成前不钳制深链，完成后越界页回到有效末页', async () => {
    const ctx = await render('/experiments/a?tab=jobs&page=99', false)
    expect(ctx.router.currentRoute.value.query.page).toBe('99')
    ctx.available.value = true; await flushPromises()
    expect(ctx.router.currentRoute.value.query.page).toBe('2')
    ctx.active.value = false; ctx.query.search.value = 'foreign'; await flushPromises()
    expect(ctx.router.currentRoute.value.query.q).toBeUndefined()
    ctx.wrapper.unmount()
  })
  it('邮箱搜索仅按用户输入发送，并保持地址不含邮箱与正常本地筛选', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const lookup = vi.fn(async () => new Set([rows[4].id.replace(/-/g, '')]))
      const ctx = await render('/experiments/a?tab=jobs', true, lookup)
      expect(lookup).not.toHaveBeenCalled()
      ctx.query.search.value = 'viewer@example.invalid'; await flushPromises()
      expect(ctx.router.currentRoute.value.fullPath).not.toContain('viewer')
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(1)
      expect(ctx.query.filteredJobs.value.map(job => job.id)).toEqual([rows[4].id])
      ctx.query.search.value = null; await flushPromises()
      expect(ctx.query.filteredJobs.value).toHaveLength(12)
      expect(lookup).toHaveBeenCalledTimes(1)
      ctx.wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
  it('切换实验取消未完成的邮箱搜索并忽略旧结果', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      let finish!: (value: ReadonlySet<string>) => void
      const lookup = vi.fn((_query: string, _signal: AbortSignal) => new Promise<ReadonlySet<string>>(resolve => { finish = resolve }))
      const ctx = await render('/experiments/a?tab=jobs', true, lookup)
      ctx.query.search.value = 'viewer@example.invalid'; await flushPromises()
      await vi.advanceTimersByTimeAsync(350)
      expect(lookup).toHaveBeenCalledTimes(1)
      const signal = lookup.mock.calls[0][1]
      await ctx.router.push('/experiments/b?tab=jobs'); await flushPromises()
      expect(signal.aborted).toBe(true)
      finish(new Set([rows[4].id.replace(/-/g, '')])); await flushPromises()
      expect(ctx.query.filteredJobs.value).toHaveLength(12)
      ctx.wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
  it('SSE 新增和删除身份会刷新匹配，状态、排序、重复快照不会产生额外查询', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const added = { ...rows[0], id: 'f0050000-0000-4000-8000-000000000099', submitted_by_user_id: 22, submitted_by: {id: 22} }
      let matched = new Set([rows[4].id.replace(/-/g, '')])
      const lookup = vi.fn(async () => matched)
      const ctx = await render('/experiments/a?tab=jobs', true, lookup)
      ctx.query.search.value = 'viewer@example.invalid'; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(1)
      expect(ctx.query.filteredJobs.value.map(job => job.id)).toEqual([rows[4].id])

      matched = new Set([rows[4].id, added.id].map(id => id.replace(/-/g, '')))
      ctx.jobs.value = [...ctx.jobs.value, added]; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(2)
      expect(ctx.query.filteredJobs.value.map(job => job.id)).toEqual([rows[4].id, added.id])
      ctx.jobs.value = ctx.jobs.value.map(job => ({ ...job, state: 'completed' })).reverse()
      ctx.jobs.value = [...ctx.jobs.value, { ...ctx.jobs.value[0] }]
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(2)
      ctx.jobs.value = ctx.jobs.value.filter(job => job.id !== added.id); await flushPromises()
      matched = new Set([rows[4].id.replace(/-/g, '')])
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(3)
      expect(ctx.query.filteredJobs.value.map(job => job.id)).toEqual([rows[4].id])

      matched = new Set()
      ctx.jobs.value = ctx.jobs.value.map(job => job.id === rows[4].id ?
        { ...job, submitted_by_user_id: 59, submitted_by: {id: 59} } : job)
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(4)
      expect(ctx.query.filteredJobs.value).toEqual([])
      expect(ctx.router.currentRoute.value.fullPath).not.toContain('viewer')
      ctx.wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
  it('初始空任务列表在 SSE 首条任务出现后重新搜索，禁用权限和空查询不发请求', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const lookup = vi.fn(async () => new Set([rows[1].id.replace(/-/g, '')]))
      const ctx = await render('/experiments/a?tab=jobs', true, lookup, [])
      ctx.query.search.value = 'viewer@example.invalid'; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).not.toHaveBeenCalled()
      ctx.jobs.value = [rows[1]]; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(1)
      expect(ctx.query.filteredJobs.value.map(job => job.id)).toEqual([rows[1].id])
      ctx.active.value = false
      ctx.jobs.value = [rows[2]]; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(1)
      await ctx.router.push('/experiments/b?tab=jobs'); await flushPromises()
      ctx.active.value = true; ctx.jobs.value = [rows[3]]; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(1)
      expect(ctx.query.search.value).toBe('')
      ctx.wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
  it('列表身份在邮箱查询期间改变时取消旧请求且不采用迟到匹配', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      const finish: Array<(match: ReadonlySet<string>) => void> = []
      const lookup = vi.fn((_query: string, _signal: AbortSignal) =>
        new Promise<ReadonlySet<string>>(resolve => finish.push(resolve)))
      const ctx = await render('/experiments/a?tab=jobs', true, lookup)
      ctx.query.search.value = 'viewer@example.invalid'; await flushPromises()
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(1)
      ctx.jobs.value = [rows[1], rows[2]]; await flushPromises()
      expect(lookup.mock.calls[0][1].aborted).toBe(true)
      await vi.advanceTimersByTimeAsync(350); await flushPromises()
      expect(lookup).toHaveBeenCalledTimes(2)
      finish[1](new Set([rows[2].id.replace(/-/g, '')])); await flushPromises()
      finish[0](new Set([rows[1].id.replace(/-/g, '')])); await flushPromises()
      expect(ctx.query.filteredJobs.value.map(job => job.id)).toEqual([rows[2].id])
      ctx.wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
  it('邮箱匹配分页严格校验，不返回邮箱值', async () => {
    const signal = new AbortController().signal
    const fetchPage = vi.fn(async (page: number) => ({
      matched_job_ids: [rows[page-1].id], maxPage: 2, currentPage: page,
    }))
    const matched = await readExperimentSubmitterEmailMatches(fetchPage, signal)
    expect([...matched]).toEqual(rows.slice(0,2).map(row => row.id.replace(/-/g, '')))
    expect(fetchPage).toHaveBeenCalledTimes(2)
  })
  it('重复query和非法排序不作为列表意图，UUID不再是任务名称排序字段', () => {
    expect(parseExperimentJobListQuery({ q: ['a', 'b'], page: ['1', '2'], pageSize: '1e1', sortBy: 'id', sortDesc: 'true' }))
      .toEqual({ search: '', page: 1, pageSize: 10, sortBy: '', descending: false })
  })
})
