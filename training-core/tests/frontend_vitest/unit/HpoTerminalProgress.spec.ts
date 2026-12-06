import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import HpoStudyDetailPanel from '../../../frontend/components/HpoStudyDetailPanel.vue'
import type { HpoStudy } from '../../../frontend/types/hpo'
import zhCN from '../../../frontend/i18n/zh-CN.json'

const study: HpoStudy = {
  id: 'one', project_id: 'project', experiment_id: 'experiment', name: '学习率搜索', state: 'paused',
  strategy: 'random', objective_metric: 'loss', direction: 'minimize', max_trials: 10, max_concurrent_trials: 2,
  trial_count: 8, completed_trial_count: 3, search_space: {}, job_template: {},
  asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100,
}
function panel(state?: string) {
  return mount(HpoStudyDetailPanel, { props: { study, trials: state ? [{ id: 'trial', study_id: study.id, project_id: study.project_id, trial_no: 1, state, params: {}, objective_value: null, rung: 0, pruned: state === 'pruned', failure_type: '', job_id: null }] : [], loading: false, trialsLoading: false, actionBusy: false, canWrite: false }, global: {
    provide: { pluginSDK: { i18n: (key: string) => Object.entries(zhCN.training_core.hpo.states).find(([name]) => key === `training_core.hpo.states.${name}`)?.[1] ?? key } },
    stubs: { VBtn: { template: '<button><slot /></button>' }, VChip: { template: '<span><slot /></span>' }, VTable: { template: '<table><slot /></table>' }, VProgressLinear: true, VIcon: true, PluginChart: { template: '<div class="plugin-chart-stub" />' } },
  } })
}
describe('HPO终态计数和合法Trial状态', () => {
  it('已创建8个、结束3个时显示3/10和30%', () => {
    const wrapper = panel()
    expect(wrapper.get('.hpo-detail__summary-card').text()).toContain('3 / 10')
    expect(wrapper.get('.hpo-detail__summary-card').text()).toContain('30%')
    wrapper.unmount()
  })
  it.each([['pending', '待提交'], ['submitted', '已提交'], ['pruned', '已剪枝']])('%s使用真实locale标签', (state, label) => {
    const wrapper = panel(state)
    expect(wrapper.get('.hpo-detail__trial-table').text()).toContain(label)
    wrapper.unmount()
  })
})
