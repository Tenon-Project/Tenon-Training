import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { metricStepAxis } from '@plugin/utils/metricStepAxis.ts'
import JobMetricPanel from '@plugin/components/JobMetricPanel.vue'
import MetricChartGrid from '@plugin/components/MetricChartGrid.vue'
import RunMetricPanel from '@plugin/RunMetricPanel.vue'

const Chart = { props: ['option'], template: '<div data-test="chart-option" />' }
const stubs = {
  PluginChart: Chart, VSelect: true, VBtn: true, VIcon: true, VProgressLinear: true, VSwitch: true,
  VTextField: true, VChip: true,
  VAlert: { template: '<div><slot /></div>' },
}
const provide = (get: ReturnType<typeof vi.fn>) => ({
  httpClient: { get }, pluginFrontendHost: { notify: vi.fn() }, pluginSDK: { i18n: (key: string) => key },
})

describe('real metric step extent', () => {
  it('uses combined bounds without modifying data and supports empty/single series', () => {
    const data = [[10, 0], [32768, 1]]
    const axis = metricStepAxis([data, [[0, 0], [100, 2]]])
    expect(axis).toMatchObject({ min: 0, max: 32768, minInterval: 1 })
    expect(axis.axisLabel.formatter(32768)).toBe('32768')
    expect(data).toEqual([[10, 0], [32768, 1]])
    expect(metricStepAxis([[[0, 0]]])).toMatchObject({ min: 0, max: 1 })
    expect(metricStepAxis([[[32768, 0]]])).toMatchObject({ min: 32767, max: 32769 })
    expect(metricStepAxis([])).toMatchObject({ min: 0, max: 1 })
  })
  it('task chart renders all metrics simultaneously and ends each on its last real step', async () => {
    const get = vi.fn().mockResolvedValue({
      status: 1,
      data: {
        list: [
          { name: 'loss', step: 512, value: 0 },
          { name: 'loss', step: 32768, value: '0.2' },
          { name: 'acc', step: 100, value: 0.9 },
        ],
      },
    })
    const wrapper = mount(JobMetricPanel, { props: { jobId: 'job', finished: true }, global: { stubs, provide: provide(get) } })
    await flushPromises()
    const charts = wrapper.findAllComponents(Chart)
    expect(charts).toHaveLength(2)
    const lossOption = wrapper.get('[data-test="metric-card-loss"]').findComponent(Chart).props('option')
    expect(lossOption.xAxis).toMatchObject({ min: 512, max: 32768, minInterval: 1 })
    expect(lossOption.series[0].data).toEqual([[512, 0], [32768, 0.2]])
    expect(lossOption.series[0].sampling).toBeUndefined()
    expect(lossOption.series[0].smooth).toBe(false)
    wrapper.unmount()
  })
  it('SDK chart uses union extents and displays a single zero-valued point', async () => {
    const get = vi.fn(async (url: string) => url.includes('/metric-names')
      ? { status: 1, data: { run_id: 'run', names: [{ name: 'loss', rank: 0, source: 'sdk' }, { name: 'loss', rank: 1, source: 'sdk' }] } }
      : { status: 1, data: { run_id: 'run', series: [
          { name: 'loss', rank: 0, source: 'sdk', points: [{ step: 0, value: '0' }] },
          { name: 'loss', rank: 1, source: 'sdk', points: [{ step: 500, value: '0.2' }, { step: 32768, value: '0.3' }] },
        ] } })
    const wrapper = mount(RunMetricPanel, { props: { runId: 'run' }, global: { stubs, provide: provide(get) } })
    await flushPromises()
    const option = wrapper.findComponent(Chart).props('option')
    expect(option.xAxis).toMatchObject({ min: 0, max: 32768, minInterval: 1 })
    expect(option.series[0]).toMatchObject({ showSymbol: true, data: [[0, 0]] })
    expect(option.series[1]).toMatchObject({ showSymbol: false, data: [[500, 0.2], [32768, 0.3]] })
    wrapper.unmount()
  })
  it('escapes HTML in tooltip formatter and memoizes chart options across filter/expand updates', async () => {
    const xssName = '<img src=x onerror=alert(1)>'
    const wrapper = mount(MetricChartGrid, {
      props: {
        charts: [
          {
            name: xssName,
            series: [{ key: 's1', label: xssName, points: [[1, 0.5], [2, 0.4]], lastValue: 0.4, lastStep: 2 }],
          },
          {
            name: 'val/acc',
            series: [{ key: 's2', label: 'val/acc', points: [[1, 0.8], [2, 0.9]], lastValue: 0.9, lastStep: 2 }],
          },
        ],
      },
      global: {
        stubs: {
          ...stubs,
          VBtn: { emits: ['click'], template: '<button type="button" v-bind="$attrs" @click="$emit(\'click\')"><slot /></button>' },
        },
        provide: provide(vi.fn()),
      },
    })
    const charts = wrapper.findAllComponents(Chart)
    const firstOptionBefore = charts[0]!.props('option')
    const formatted = firstOptionBefore.tooltip.formatter([
      { axisValueLabel: '<b>2</b>', seriesName: xssName, value: [2, 0.4] },
    ])
    expect(formatted).toContain('&lt;img src=x onerror=alert(1)&gt;')
    expect(formatted).toContain('&lt;b&gt;2&lt;/b&gt;')
    expect(formatted).not.toContain('<img')
    expect(formatted).toContain('step 2: 0.4')
    await wrapper.setProps({ smooth: true })
    expect(wrapper.findAllComponents(Chart)[0]!.props('option').series[0].data).toEqual([[1, 0.5], [2, 0.4]])
    expect(wrapper.findAllComponents(Chart)[0]!.props('option').series[0].smooth).toBe(true)
    await wrapper.setProps({ smooth: false })
    const unchangedOption = wrapper.findAllComponents(Chart)[0]!.props('option')

    // Expanding another card must not recreate option object identity for unaffected charts
    await wrapper.get('[data-test="metric-expand-val/acc"]').trigger('click')
    expect(wrapper.findAllComponents(Chart)[0]!.props('option')).toBe(unchangedOption)
    wrapper.unmount()
  })
  it.each([
    {run_id:'foreign',series:[{name:'loss',rank:0,source:'sdk',points:[{step:1,value:'0.9'}]}]},
    {run_id:'run',series:[{name:'loss',rank:0,source:'sdk',points:[{step:1,value:''}]}]},
    {run_id:'run',series:[{name:'loss',rank:0,source:'sdk',points:[{step:-1,value:'0'}]}]},
    {run_id:'run',series:[{name:'loss',rank:0,source:'sdk',points:[{step:1.2,value:'0'}]}]},
    {run_id:'run',series:[{name:'loss',rank:0,source:'sdk',points:[{step:1,value:'0x20'}]}]},
  ])('拒绝错误Run/非法指标值 %j，不伪造0或删点成功', async malformed => {
    const get=vi.fn(async(url:string)=>url.includes('/metric-names')
      ? {status:1,data:{run_id:'run',names:[{name:'loss',rank:0,source:'sdk'}]}}
      : {status:1,data:malformed})
    const wrapper=mount(RunMetricPanel,{props:{runId:'run'},global:{stubs,provide:provide(get)}})
    await flushPromises()
    expect(wrapper.findAllComponents(Chart)).toHaveLength(0)
    expect(wrapper.text()).toContain('无法加载指标数据')
    expect(wrapper.emitted('metrics-loaded')?.at(-1)?.[0]).toMatchObject({complete:false,entries:[]})
    wrapper.unmount()
  })
  it('权限撤销后不保留之前任务的图和可用证明', async()=>{
    let revoked=false
    const get=vi.fn(async(url:string)=>{
      if(revoked) throw {response:{status:403}}
      return url.includes('/metric-names')?{status:1,data:{run_id:'run',names:[{name:'loss',rank:0,source:'sdk'}]}}:{status:1,data:{run_id:'run',series:[{name:'loss',rank:0,source:'sdk',points:[{step:1,value:'0.123456789'}]}]}}
    })
    const wrapper=mount(RunMetricPanel,{props:{runId:'run'},global:{stubs,provide:provide(get)}});await flushPromises()
    const option=wrapper.findComponent(Chart).props('option');expect(option.tooltip.formatter([{value:[1,0.123456789],seriesName:'loss'}])).toContain('0.123456789')
    revoked=true; await wrapper.get('[data-test="run-metric-refresh"]').trigger('click');await flushPromises()
    expect(wrapper.findAllComponents(Chart)).toHaveLength(0);expect(wrapper.emitted('metrics-loaded')?.at(-1)?.[0]).toMatchObject({complete:false,entries:[]})
    wrapper.unmount()
  })

})
