import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ExperimentReportContent from '../../../frontend/components/ExperimentReportContent.vue'
import type { ExperimentReportRecord, ReportSnapshot } from '../../../frontend/utils/experimentReport'

const report: ExperimentReportRecord = {
  id: 'report-1', project_id: 'project-1', title: 'Ablation', format: 'markdown',
  snapshot: {}, size_bytes: 20, created_by_user_id: 1,
}

function render(values: Array<{run_id: string; value: string}>) {
  const snapshot: ReportSnapshot = {
    title: 'Ablation', markdown: '# Ablation',
    comparison: {
      runs: [
        { id: 'baseline', name: 'Baseline', status: 'finished', framework: 'pytorch' },
        { id: 'augmented', name: 'Augmented', status: 'finished', framework: 'pytorch' },
      ],
      metrics: [], tags: [], rankings: {},
      params: [{ key: 'learning_rate', values }],
    },
  }
  return mount(ExperimentReportContent, {
    props: { report, snapshot },
    global: { stubs: { ReportMetricChart: true } },
  })
}

describe('Experiment report parameter columns', () => {
  it('aligns reversed API values with the run headers by identity', () => {
    const wrapper = render([
      { run_id: 'augmented', value: '0.0005' },
      { run_id: 'baseline', value: '0.001' },
    ])
    expect(wrapper.find('.report-key-table thead').text()).toContain('BaselineAugmented')
    expect(wrapper.findAll('.report-key-table tbody td').map(cell => cell.text())).toEqual(['0.001', '0.0005'])
  })

  it('keeps absent parameters in their own column and excludes foreign values', () => {
    const wrapper = render([
      { run_id: 'augmented', value: '0.0005' },
      { run_id: 'foreign-run', value: 'private-parameter' },
    ])
    expect(wrapper.findAll('.report-key-table tbody td').map(cell => cell.text())).toEqual(['—', '0.0005'])
    expect(wrapper.text()).not.toContain('private-parameter')
  })
})
