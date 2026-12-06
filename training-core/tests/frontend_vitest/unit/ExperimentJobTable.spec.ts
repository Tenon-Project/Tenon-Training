import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ExperimentJobTable from '../../../frontend/components/ExperimentJobTable.vue'
import { parseExperimentJobPage } from '../../../frontend/composables/experimentDetailParsers.ts'

const project = 'f0050000-0000-4000-8000-000000000001', experiment = 'f0050000-0000-4000-8000-000000000002'
const job = parseExperimentJobPage({ list: [{ id: 'f0050000-0000-4000-8000-000000000003', project_id: project, experiment_id: experiment, state: 'failed', can_archive: true, dataset_version_ids: [], dataset_version_labels: [], entrypoint: 'LongTaskName'.repeat(20), estimated_gpu_hours: '2.00' }], maxPage: 1, currentPage: 1 }, experiment, project, 1).list[0]!
beforeEach(() => { vi.stubGlobal('visualViewport', undefined); vi.stubGlobal('innerWidth', 390) })
afterEach(() => vi.unstubAllGlobals())
async function render(selectedIds: string[] = [], busy = false, canCompare = true, overrides: Partial<InstanceType<typeof ExperimentJobTable>['$props']> = {}) {
  const vuetify = createVuetify({ components })
  vuetify.display.width.value = 390
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(ExperimentJobTable, {
    jobs: [job], selectedIds, maxSelection: 1, busy, canCompare, canArchive: () => false, jobName: item => item.entrypoint ?? 'Job', hours: String, time: value => value ?? '—', ...overrides,
  }) }) }), { global: { plugins: [vuetify] } })
  await flushPromises()
  return { wrapper, table: wrapper.getComponent(ExperimentJobTable) }
}
describe('实验任务手机行与原分页', () => {
  it('任务名称按入口排序，避免显示名称却按内部UUID排序', async () => {
    const ctx = await render([], false, false, { jobs: [{ ...job, id: 'f0050000-0000-4000-8000-000000000004', entrypoint: 'alpha.py' }, { ...job, entrypoint: 'zeta.py' }], sortBy: 'entrypoint' })
    expect(ctx.wrapper.findAll('.experiment-job-card__name-state > button').map(item => item.text())).toEqual(['alpha.py', 'zeta.py'])
    ctx.wrapper.unmount()
  })
  it('无追踪权限不显示比较勾选', async () => {
    const ctx = await render([], false, false)
    expect(ctx.wrapper.findComponent(components.VCheckboxBtn).exists()).toBe(false)
    ctx.wrapper.unmount()
  })
  it('手机详情与勾选直接可见，不创建只读更多或嵌套卡片', async () => {
    const ctx = await render()
    expect(ctx.wrapper.find('.experiment-job-table__mobile-row').exists()).toBe(true)
    expect(ctx.wrapper.find('.experiment-job-card__heading').text()).toContain(job.entrypoint)
    expect(ctx.wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    expect(ctx.wrapper.findAll('.v-card')).toHaveLength(0)
    await ctx.wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(ctx.table.emitted('details')).toEqual([[job.id]])
    expect(ctx.wrapper.find('.v-data-table-footer').exists()).toBe(true)
    ctx.wrapper.unmount()
  })
  it('达到比较上限后额外事件不会选中任务', async () => {
    const ctx = await render(['another'])
    await ctx.wrapper.findComponent(components.VCheckboxBtn).trigger('click')
    expect(ctx.table.emitted('select')).toBeUndefined()
    ctx.wrapper.unmount()
  })
  it('已选中的任务仍可以取消选择', async () => {
    const ctx = await render([job.id])
    await ctx.wrapper.findComponent(components.VCheckboxBtn).trigger('click')
    expect(ctx.table.emitted('select')).toEqual([[job.id]])
    ctx.wrapper.unmount()
  })
  it('写入在途禁止勾选与详情', async () => {
    const ctx = await render([], true)
    await ctx.wrapper.findComponent(components.VCheckboxBtn).trigger('click')
    expect(ctx.table.emitted('select')).toBeUndefined()
    expect(ctx.wrapper.get('[aria-label="查看详情"]').attributes('disabled')).toBeDefined()
    ctx.wrapper.unmount()
  })
})
