import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import HpoStudyDetailPanel from '../../../frontend/components/HpoStudyDetailPanel.vue'
import type { HpoStudy } from '../../../frontend/types/hpo.ts'

const study: HpoStudy = {
  id: 'study-one', project_id: 'project-one', experiment_id: 'experiment-one',
  name: '道路巡检学习率对比'.repeat(10), state: 'draft', strategy: 'random', objective_metric: 'loss',
  direction: 'minimize', max_trials: 10, max_concurrent_trials: 1,
  search_space: {}, job_template: { entrypoint: 'train.py', env_preset_version_id: '6e4b9ec0-9a2d-435c-bcff-3b086f14c0e9', code_snapshot_id: '8b2d1a97-c101-4c52-a8dd-4b1e3b6f2100' },
  asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100,
}
function harness(canWrite = false, mobile = true) {
  return mount(HpoStudyDetailPanel, { props: { study, trials: [], loading: false, trialsLoading: false, actionBusy: false, canWrite, mobile },
    global: { stubs: { PluginChart: true, VTable: { template: '<table><slot /></table>' }, VBtn: { props: ['disabled', 'title'], emits: ['click'], template: '<button :disabled="disabled" :title="title" @click="$emit(\'click\')"><slot /></button>' }, VChip: { template: '<span><slot /></span>' }, VProgressLinear: true, VIcon: true } } })
}
describe('HPO共用详情面板', () => {
  it('失败原因优先展示已知错误码，旧数据回退到分类', async () => {
    const wrapper = harness()
    const trial = { id: 't', study_id: study.id, project_id: study.project_id, trial_no: 1, state: 'failed', params: {}, failure_type: 'runner' }
    await wrapper.setProps({ trials: [{ ...trial, failure_code: 'gpu_ambiguous' }] })
    expect(wrapper.text()).toContain('training_core.hpo.detailPanel.failures.gpu_ambiguous')
    await wrapper.setProps({ trials: [{ ...trial, failure_code: 'private-error' }] })
    expect(wrapper.text()).toContain('training_core.hpo.detailPanel.failures.runner')
    expect(wrapper.text()).not.toContain('private-error')
    wrapper.unmount()
  })
  it.each([0, false, 'adam'])('固定超参数值%s显示为实值', async val => {
    const wrapper = harness()
    await wrapper.setProps({ study: { ...study, search_space: { fixed: { type: 'const', val } } } })
    const row = wrapper.get('.hpo-detail__search-row:not(.hpo-detail__search-row--heading)')
    expect(row.text()).toContain(String(val))
    expect(row.text()).toContain('training_core.hpo.parameterTypes.const')
    wrapper.unmount()
  })
  it('只读用户保留关闭和刷新，不产生启动或取消入口', async () => {
    const wrapper = harness()
    expect(wrapper.text()).not.toContain('training_core.hpo.start')
    expect(wrapper.findAll('button').some(button => button.text() === 'training_core.hpo.cancel')).toBe(false)
    await wrapper.get('button[aria-label="training_core.common.actions.close"]').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })
  it('折叠长标题可展开，切换资源后恢复折叠', async () => {
    const wrapper = harness()
    await wrapper.get('button[aria-label="training_core.sheet.expandTitle"]').trigger('click')
    expect(wrapper.find('button[aria-expanded="true"]').exists()).toBe(true)
    await wrapper.setProps({ study: { ...study, id: 'study-two' } })
    expect(wrapper.find('button[aria-expanded="false"]').exists()).toBe(true)
    wrapper.unmount()
  })
  it('手机手柄关闭只发出界面关闭事件', async () => {
    const wrapper = harness()
    await wrapper.get('button[aria-label="training_core.sheet.close"]').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
    expect(wrapper.emitted('cancel')).toBeUndefined()
    wrapper.unmount()
  })
  it('管理员启动与取消仍走原事件，忙碌时禁用', async () => {
    const wrapper = harness(true, false)
    const start = wrapper.findAll('button').find(button => button.text() === 'training_core.hpo.start')!
    await start.trigger('click')
    expect(wrapper.emitted('start')).toHaveLength(1)
    await wrapper.setProps({ actionBusy: true })
    expect(start.attributes('disabled')).toBeDefined()
    expect(wrapper.find('button[aria-label="training_core.sheet.close"]').exists()).toBe(false)
    wrapper.unmount()
  })
  it('详情加载或失败禁用操作但保留按钮，未伪造业务运行中状态', async () => {
    const wrapper = harness(true)
    await wrapper.setProps({ actionsDisabled: true })
    const start = wrapper.findAll('button').find(button => button.text() === 'training_core.hpo.start')!
    expect(start.attributes('disabled')).toBeDefined()
    expect(wrapper.emitted('start')).toBeUndefined()
    wrapper.unmount()
  })
})
