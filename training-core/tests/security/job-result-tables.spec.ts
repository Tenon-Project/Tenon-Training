import { mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it } from 'vitest'
import JobArtifactsTable from '../../frontend/components/JobArtifactsTable.vue'
import JobCheckpointsTable from '../../frontend/components/JobCheckpointsTable.vue'
import zhCN from '../../frontend/i18n/zh-CN.json'

function globalOptions() {
  return { plugins: [createVuetify({ components })], provide: { pluginSDK: { i18n: (key: string) => {
    const value = key.split('.').reduce<unknown>((entry, segment) => entry && typeof entry === 'object' ? (entry as Record<string, unknown>)[segment] : undefined, zhCN)
    return typeof value === 'string' ? value : key
  } } } }
}
const artifact = { id: 'artifact-1', name: '<img src=x onerror=alert(1)>', artifact_type: 'other', object_key: 'artifacts/sample.txt', size_bytes: 0, source: 'user' }
const checkpoint = { id: 'checkpoint-1', step: 123456789, metric_name: 'accuracy', metric_value: 0, retention_policy: 'keep', is_latest: true, is_best: true, artifact: { id: artifact.id, object_key: artifact.object_key } }

describe('任务结果表权限与展示边界', () => {
  it('只读产出物不显示删除，名称按文本转义，真实零值不丢失', async () => {
    const wrapper = mount(JobArtifactsTable, { props: { items: [artifact], canDelete: false, busy: false, downloadingId: '', deletingId: '' }, global: globalOptions() })
    try {
      expect(wrapper.text()).toContain(artifact.name)
      expect(wrapper.find('img').exists()).toBe(false)
      expect(wrapper.text()).toContain('0 B')
      expect(wrapper.text()).toContain('用户上传')
      expect(wrapper.find('[aria-label="删除"]').exists()).toBe(false)
      expect(wrapper.get('[role="region"]').attributes('tabindex')).toBe('0')
      await wrapper.get('[aria-label="下载"]').trigger('click')
      expect(wrapper.emitted('download')).toEqual([[artifact.id]])
      await wrapper.setProps({ canDelete: true })
      await wrapper.get('[aria-label="删除"]').trigger('click')
      expect(wrapper.emitted('delete')).toEqual([[artifact.id]])
      await wrapper.setProps({ busy: true })
      expect(wrapper.findAll('button').every(button => button.attributes('disabled') !== undefined)).toBe(true)
      await wrapper.get('[aria-label="删除"]').trigger('click')
      expect(wrapper.emitted('delete')).toHaveLength(1)
    } finally { wrapper.unmount() }
  })

  it.each([null, ' ', 'invalid', -1])('未知大小不伪造零，未知类型与来源使用产品词典 %s', size => {
    const wrapper = mount(JobArtifactsTable, { props: { items: [{ ...artifact, size_bytes: size, artifact_type: 'future', source: 'internal-raw-source' }], canDelete: false, busy: false, downloadingId: '', deletingId: '' }, global: globalOptions() })
    try {
      expect(wrapper.text()).not.toContain('0 B')
      expect(wrapper.text()).not.toContain('internal-raw-source')
      expect(wrapper.text()).toContain(zhCN.training_core.jobDetail.artifacts.types.unknown)
      expect(wrapper.text()).toContain(zhCN.training_core.jobDetail.artifacts.sources.unknown)
    } finally { wrapper.unmount() }
  })

  it('Checkpoint保留零指标和标记，权限决定写入口，动作发出准确资源身份', async () => {
    const wrapper = mount(JobCheckpointsTable, { props: { items: [checkpoint], canWrite: false, busy: false, downloadingId: '', markingId: '' }, global: globalOptions() })
    try {
      expect(wrapper.text()).toContain('accuracy = 0')
      expect(wrapper.text()).toContain('最新')
      expect(wrapper.text()).toContain('最佳')
      expect(wrapper.text()).toContain('sample.txt')
      expect(wrapper.find('[aria-label="标记为最新"]').exists()).toBe(false)
      expect(wrapper.find('[aria-label="标记为最佳"]').exists()).toBe(false)
      await wrapper.get('[aria-label="下载"]').trigger('click')
      expect(wrapper.emitted('download')).toEqual([[artifact.id]])
      await wrapper.setProps({ canWrite: true })
      await wrapper.get('[aria-label="标记为最新"]').trigger('click')
      await wrapper.get('[aria-label="标记为最佳"]').trigger('click')
      expect(wrapper.emitted('mark')).toEqual([[checkpoint.id, 'latest'], [checkpoint.id, 'best']])
      await wrapper.setProps({ busy: true })
      expect(wrapper.findAll('button').every(button => button.attributes('disabled') !== undefined)).toBe(true)
    } finally { wrapper.unmount() }
  })

  it('未报告的来源和保留策略不猜测为Runner或保留', () => {
    const artifacts = mount(JobArtifactsTable, { props: { items: [{ ...artifact, source: null }], canDelete: false, busy: false, downloadingId: '', deletingId: '' }, global: globalOptions() })
    const checkpoints = mount(JobCheckpointsTable, { props: { items: [{ ...checkpoint, retention_policy: null }], canWrite: false, busy: false, downloadingId: '', markingId: '' }, global: globalOptions() })
    try {
      expect(artifacts.text()).toContain(zhCN.training_core.jobDetail.artifacts.sources.unknown)
      expect(artifacts.text()).not.toContain('Runner')
      expect(checkpoints.get('tbody td:nth-child(3)').text()).toBe(zhCN.training_core.jobDetail.checkpoints.policies.unknown)
    } finally { artifacts.unmount(); checkpoints.unmount() }
  })
})
