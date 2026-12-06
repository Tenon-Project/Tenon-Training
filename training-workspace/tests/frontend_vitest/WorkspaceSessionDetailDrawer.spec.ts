import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import WorkspaceSessionDetailDrawer from '../../frontend/components/WorkspaceSessionDetailDrawer.vue'

const passThrough = { template: '<div><slot /></div>' }
function render(windowCount: number, error = '') {
  return mount(WorkspaceSessionDetailDrawer, {
    props: {
      modelValue: true, compactMobile: false, panel: 'traffic', workspace: null, loading: false, error,
      operations: [], nowMs: 0,
      trafficSummary: { workspace_id: '76805f10-386a-46b1-b94e-eddf28a813b4', window_count: windowCount,
        ingress_bytes: 0, egress_bytes: 0, peak_connections: 0, active_milliseconds: 0,
        rate_limit_events: 0, backpressure_milliseconds: 0, abnormal_disconnects: 0 },
      formatTime: value => value || '', formatBytes: value => `${value} B`, formatDuration: value => `${value} ms`,
    },
    global: { stubs: { VNavigationDrawer: passThrough, VCard: passThrough, VCardTitle: passThrough,
      VCardText: passThrough, VCardActions: passThrough, VChip: passThrough, VIcon: passThrough,
      VSpacer: passThrough, VAlert: { template: '<div role="alert"><slot /></div>' },
      VBtn: { template: '<button><slot /></button>' } } },
  })
}

describe('会话详情流量事实', () => {
  it('未采集窗口显示空态，不显示测量全零标签', () => {
    const wrapper = render(0)
    expect(wrapper.text()).toContain('暂无流量用量。')
    expect(wrapper.text()).not.toContain('峰值连接 0')
    expect(wrapper.text()).not.toContain('传入 0 B')
    wrapper.unmount()
  })

  it('真实采集窗口即使数值为零仍显示测量结果', () => {
    const wrapper = render(1)
    expect(wrapper.text()).toContain('峰值连接 0')
    expect(wrapper.text()).toContain('传入 0 B')
    expect(wrapper.text()).not.toContain('暂无流量用量。')
    wrapper.unmount()
  })

  it('读取失败优先展示错误和重试，不能显示为空态', () => {
    const wrapper = render(0, '无法加载流量用量，请重试。')
    expect(wrapper.get('[role="alert"]').text()).toContain('无法加载流量用量，请重试。')
    expect(wrapper.text()).toContain('重试')
    expect(wrapper.text()).not.toContain('暂无流量用量。')
    wrapper.unmount()
  })

  it('关闭时不残留详情内容，诊断模式不渲染运行状态', async () => {
    const wrapper = render(1)
    await wrapper.setProps({ modelValue: false })
    expect(wrapper.text()).not.toContain('传入')
    await wrapper.setProps({ modelValue: true, panel: 'diagnostics' })
    expect(wrapper.text()).not.toContain('传入')
    wrapper.unmount()
  })
})
