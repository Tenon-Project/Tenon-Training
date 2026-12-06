import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it } from 'vitest'
import { parseExperimentJobPage } from '../../frontend/composables/experimentDetailParsers.ts'
import { parseExperimentJobListQuery, useExperimentJobListQuery } from '../../frontend/composables/useExperimentJobListQuery.ts'

const pid = 'f0050000-0000-4000-8000-000000000001', eid = 'f0050000-0000-4000-8000-000000000002'
const rows = parseExperimentJobPage({ list: Array.from({ length: 12 }, (_, index) => ({ id: `f0050000-0000-4000-8000-${String(index + 10).padStart(12, '0')}`, project_id: pid, experiment_id: eid, entrypoint: `train-${index}.py`, state: 'failed', can_archive: false, dataset_version_ids: [], dataset_version_labels: [] })), maxPage: 1, currentPage: 1 }, eid, pid, 1).list
async function render(url: string, ready = true) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/experiments/:id', component: { template: '<div />' } }] })
  await router.push(url); await router.isReady()
  const active = ref(true), available = ref(ready), jobs = ref(rows)
  let query!: ReturnType<typeof useExperimentJobListQuery>
  const wrapper = mount(defineComponent({ setup() { query = useExperimentJobListQuery({ jobs, active, ready: available, searchText: job => `${job.entrypoint} ${job.state}` }); return () => h('div') } }), { global: { plugins: [router] } })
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
  it('重复query和非法排序不作为列表意图，UUID不再是任务名称排序字段', () => {
    expect(parseExperimentJobListQuery({ q: ['a', 'b'], page: ['1', '2'], pageSize: '1e1', sortBy: 'id', sortDesc: 'true' }))
      .toEqual({ search: '', page: 1, pageSize: 10, sortBy: '', descending: false })
  })
})
