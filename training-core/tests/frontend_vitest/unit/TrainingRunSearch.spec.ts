import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import TrainingRunSearch from '../../../frontend/TrainingRunSearch.vue'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

async function renderSearch() {
  const notify = vi.fn()
  const post = vi.fn().mockResolvedValueOnce({ items: [{ id: 'a' }, { id: 'b' }], total: 2 })
  const stubs = Object.fromEntries(
    'PluginChart VAlert VBtn VBtnToggle VCard VCardText VCardTitle VCheckbox VCheckboxBtn VChip VCol VContainer VDataTable VDialog VDivider VExpandTransition VExpansionPanel VExpansionPanelText VExpansionPanelTitle VExpansionPanels VIcon VList VListItem VListItemSubtitle VListItemTitle VProgressLinear VRow VSelect VSpacer VTable VTextField VTooltip'
      .split(' ').map(name => [name, true]),
  )
  const wrapper = mount(TrainingRunSearch, {
    props: { projectId: 'project-1' },
    global: { stubs, provide: {
      httpClient: { get: vi.fn().mockResolvedValue([]), post },
      pluginFrontendHost: { notify },
      pluginSDK: { i18n: (key: string) => key },
    } },
  })
  await flushPromises()
  return { post, notify, state: wrapper.vm.$.setupState }
}

it('clears stale rows and selection when a new query fails', async () => {
  const { state, post, notify } = await renderSearch()
  expect(state.items).toHaveLength(2)
  state.selectedRunIds = ['a', 'b']
  post.mockRejectedValueOnce({ response: { status: 400, data: { message: 'Invalid filter' } } })
  await state.search()
  expect(state.items).toEqual([])
  expect(state.selectedRunIds).toEqual([])
  expect(state.searchError).toBe('Invalid filter')
  expect(notify).toHaveBeenCalledWith('Invalid filter', 'error')
})

it('coalesces concurrent saves and reuses keys only for retries of the same intent', async () => {
  const { state, post } = await renderSearch()
  state.newViewName = 'first'
  post.mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ id: 'one' })
  await Promise.all([state.saveView(), state.saveView()])
  expect(post).toHaveBeenCalledTimes(2)
  expect(state.newViewName).toBe('first')
  await state.saveView()
  state.selectedRunIds = ['a', 'b']
  state.newComparisonSetName = 'first'
  await state.createComparisonSet()
  const keys = post.mock.calls.slice(1).map(call => call[2].headers['Idempotency-Key'])
  expect(keys).toHaveLength(3)
  expect(keys[0]).toBeTruthy()
  expect(keys[0]).toBe(keys[1])
  expect(keys[2]).not.toBe(keys[0])
})

it('builds ECharts parallel coordinates and scatter plot options from visualize responses (U-25)', async () => {
  const { state, post } = await renderSearch()
  state.selectedRunIds = ['a', 'b']

  post.mockResolvedValueOnce({
    runs: ['a', 'b'],
    dimensions: [
      { name: 'param.lr', kind: 'param', key: 'lr' },
      { name: 'metric.loss', kind: 'metric', key: 'loss' },
      { name: 'param.opt', kind: 'param', key: 'opt' },
    ],
    points: [
      { run_id: 'a', run_name: 'run-a', values: { 'param.lr': '0.01', 'metric.loss': '0.25', 'param.opt': 'adam' } },
      { run_id: 'b', run_name: 'run-b', values: { 'param.lr': '0.001', 'metric.loss': '0.18', 'param.opt': 'sgd' } },
    ],
  })
  await state.loadParallelCoordinates()
  expect(state.parallelChartOption).toBeTruthy()
  expect(state.parallelChartOption.parallelAxis).toHaveLength(3)
  expect(state.parallelChartOption.parallelAxis[0].type).toBe('value')
  expect(state.parallelChartOption.parallelAxis[2].type).toBe('category')
  expect(state.parallelChartOption.series[0].type).toBe('parallel')
  expect(state.parallelChartOption.series[0].data).toHaveLength(2)

  state.visualizeForm.x_axis = 'param.lr'
  state.visualizeForm.y_axis = 'metric.loss'
  state.visualizeForm.color_by = 'param.opt'
  post.mockResolvedValueOnce({
    runs: ['a', 'b'],
    x_axis: { name: 'param.lr', kind: 'param', key: 'lr' },
    y_axis: { name: 'metric.loss', kind: 'metric', key: 'loss' },
    color_by: { name: 'param.opt', kind: 'param', key: 'opt' },
    points: [
      { run_id: 'a', run_name: 'run-a', x: '0.01', y: '0.25', color: 'adam' },
      { run_id: 'b', run_name: 'run-b', x: '0.001', y: '0.18', color: 'sgd' },
    ],
  })
  await state.loadScatterPlot()
  expect(state.scatterChartOption).toBeTruthy()
  expect(state.scatterChartOption.series).toHaveLength(2)
  expect(state.scatterChartOption.series[0].type).toBe('scatter')
  expect(state.scatterChartOption.series.map((s: { name: string }) => s.name)).toEqual(['adam', 'sgd'])
})
