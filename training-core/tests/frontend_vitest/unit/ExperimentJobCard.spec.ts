import { mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it } from 'vitest'
import ExperimentJobCard from '../../../frontend/components/ExperimentJobCard.vue'
import { parseExperimentJobPage } from '../../../frontend/composables/experimentDetailParsers.ts'

const project = 'f0050000-0000-4000-8000-000000000001', experiment = 'f0050000-0000-4000-8000-000000000002'
const job = parseExperimentJobPage({ list: [{ id: 'f0050000-0000-4000-8000-000000000003', project_id: project, experiment_id: experiment, state: 'failed', can_archive: false, dataset_version_ids: [], dataset_version_labels: [] }], maxPage: 1, currentPage: 1 }, experiment, project, 1).list[0]!
function render(showSelection = false) {
  return mount(ExperimentJobCard, { props: { job, name: 'train.py', createdAt: '08/27 04:20', timeLabel: '最近更新', secondary: '2 × GPU · ≥ 24 GB', secondaryLabel: 'GPU 请求', busy: false, canArchive: false, showSelection,
    facts: [{ key: 'env', label: '环境', value: 'PyTorch CUDA Runtime v1' }, { key: 'dataset', label: '数据集', value: 'ImageNet Mini v2026.08' }], footnote: '诊断可用 · 2 项' }, global: { plugins: [createVuetify({ components })] } })
}
describe('实验任务共用紧凑卡片', () => {
  it('概览展示完整任务状态及真实资源，无额外卡片框或空更多', async () => {
    const wrapper = render()
    expect(wrapper.get('.experiment-job-card__heading').text()).toContain('train.py')
    expect(wrapper.get('.experiment-job-card__heading').text()).toContain('失败')
    expect(wrapper.findAll('dd').map(field => field.text())).toEqual(['PyTorch CUDA Runtime v1', 'ImageNet Mini v2026.08'])
    expect(wrapper.text()).toContain('2 × GPU · ≥ 24 GB')
    expect(wrapper.text()).toContain('诊断可用 · 2 项')
    expect(wrapper.findAll('.v-card')).toHaveLength(0)
    expect(wrapper.find('[aria-label="更多操作"]').exists()).toBe(false)
    await wrapper.get('[aria-label="查看详情"]').trigger('click')
    expect(wrapper.emitted('details')).toHaveLength(1)
    wrapper.unmount()
  })
  it('比较保留任务名aria，短标签和禁用事件边界', async () => {
    const wrapper = render(true)
    expect(wrapper.get('[aria-label="选择 train.py 进行对比"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('纳入对比')
    await wrapper.findComponent(components.VCheckboxBtn).trigger('click')
    expect(wrapper.emitted('select')).toHaveLength(1)
    await wrapper.setProps({ selectionDisabled: true })
    await wrapper.findComponent(components.VCheckboxBtn).trigger('click')
    expect(wrapper.emitted('select')).toHaveLength(1)
    wrapper.unmount()
  })
})
