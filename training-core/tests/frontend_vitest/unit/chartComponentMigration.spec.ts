import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const pluginRoot = resolve(process.cwd(), '../src/plugins/training/training-core')

/** 读取插件前端源码。 */
function readFrontend(relativePath: string): string {
  return readFileSync(resolve(pluginRoot, 'frontend', relativePath), 'utf8')
}

/** 本次迁移涉及的全部图表组件。 */
const CHART_COMPONENTS = [
  'components/ResourceLineChart.vue',
  'components/ExperimentReportMetricChart.vue',
  'components/MetricComparisonChart.vue',
  'components/RunComparisonPanel.vue',
  'components/HpoStudyDetailPanel.vue',
  'components/MetricChartGrid.vue',
]

describe('training-core chart components', () => {
  it.each(CHART_COMPONENTS)('%s uses the host PluginChart component', relativePath => {
    const source = readFrontend(relativePath)

    expect(source).toContain('@tenon/plugin-ui')
    expect(source).toContain('PluginChart')
  })

  it.each(CHART_COMPONENTS)('%s does not import a chart library directly', relativePath => {
    const source = readFrontend(relativePath).toLowerCase()

    expect(source).not.toContain('chart.js')
    expect(source).not.toContain('chartjs')
    expect(source).not.toContain('from \'echarts\'')
  })

  it.each(CHART_COMPONENTS)('%s keeps a documented empty state', relativePath => {
    const source = readFrontend(relativePath)

    // 每个图表都必须显式处理空数据，不能只画一片空白。
    const hasEmptyBranch = source.includes('v-else')
      || source.includes('empty')
      || source.includes('暂无')
    expect(hasEmptyBranch).toBe(true)
  })

  it('routes Run and Job metrics through the shared host chart grid', () => {
    for (const file of ['RunMetricPanel.vue', 'components/JobMetricPanel.vue']) {
      const source = readFrontend(file)
      expect(source).toContain('MetricChartGrid')
      expect(source).not.toContain("from 'echarts'")
    }
  })

  it('keeps the resource line chart free of wide any annotations', () => {
    const source = readFrontend('components/ResourceLineChart.vue')

    expect(/\bany\b/.test(source)).toBe(false)
  })

  it('declares the HPO trend, distribution and parallel charts through the host component', () => {
    const source = readFrontend('components/HpoStudyDetailPanel.vue')

    expect(source).toContain('trendOption')
    expect(source).toContain('distributionOption')
    expect(source).toContain('parallelOption')
  })

  it('keeps comparison charts as multi-line without stacking areas', () => {
    const source = readFrontend('components/MetricComparisonChart.vue')

    // 多任务横比若填充面积会互相遮挡，必须只描线。
    expect(source).not.toContain('areaStyle')
  })

  it('does not pre-compute svg pixel coordinates for the run metric panel', () => {
    const source = readFrontend('RunMetricPanel.vue')

    expect(source).not.toContain('polyline')
    expect(source).not.toContain('gridX')
    expect(source).not.toContain('gridY')
  })
})
