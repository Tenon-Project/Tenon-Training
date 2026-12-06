import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import HpoStudyDetailPanel from '../../../frontend/components/HpoStudyDetailPanel.vue'
import { trainingApiErrorCode } from '../../../frontend/composables/useTrainingApi'
import type { HpoStudy } from '../../../frontend/types/hpo'
import zhCN from '../../../frontend/i18n/zh-CN.json'

const study: HpoStudy = { id: 'one', project_id: 'project', experiment_id: 'experiment', name: 'learning rate', state: 'draft', strategy: 'random', objective_metric: 'loss', direction: 'minimize', max_trials: 10, max_concurrent_trials: 1, search_space: {}, job_template: {}, asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100 }

describe('HPO操作失败反馈', () => {
  it('操作错误出现在当前详情正文，保留原业务状态且不提供错误的读取重试', () => {
    const wrapper = mount(HpoStudyDetailPanel, { props: { study, trials: [], loading: false, trialsLoading: false, actionBusy: false, canWrite: false, actionError: 'Study 创建者必须加入项目后才能启动。' }, global: { provide: { pluginSDK: { i18n: (key: string) => key === 'training_core.hpo.states.draft' ? zhCN.training_core.hpo.states.draft : key } }, stubs: { VBtn: { template: '<button><slot /></button>' }, VChip: { template: '<span><slot /></span>' }, VAlert: { template: '<div role="alert"><slot /></div>' }, VProgressLinear: true, VIcon: true } } })
    expect(wrapper.get('.sm-detail-panel__body .hpo-detail__action-error').text()).toContain('Study 创建者必须加入项目')
    expect(wrapper.get('.hpo-detail__meta').text()).toContain('草稿')
    expect(wrapper.get('.hpo-detail__action-error').findAll('button')).toHaveLength(0)
    wrapper.unmount()
  })
  it('只读取HTTP响应中的字符串错误码，不回显后端错误内容', () => {
    expect(trainingApiErrorCode({ response: { data: { code: 'training.hpo.executor_not_member' } } })).toBe('training.hpo.executor_not_member')
    for (const error of [null, new Error('internal'), { code: 'not-http' }, { response: { data: 'sensitive' } }, { response: { data: { code: 7 } } }]) expect(trainingApiErrorCode(error)).toBeNull()
  })
})
