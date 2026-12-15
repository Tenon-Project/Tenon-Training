import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import TensorBoardSessionsPanel from '../../../frontend/TensorBoardSessionsPanel.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

const pass = { template: '<div><slot /></div>' }
function harness(get: ReturnType<typeof vi.fn>) {
  const notify = vi.fn()
  const labels: Record<string, string> = {
    'training_core.tensorboardSessions.loadFailed': zhCN.training_core.tensorboardSessions.loadFailed,
    'training_core.common.actions.refresh': zhCN.training_core.common.actions.refresh,
    'training_core.common.actions.retry': zhCN.training_core.common.actions.retry,
  }
  const wrapper = mount(TensorBoardSessionsPanel, {
    props: { projectId: 'project-a', runId: 'run-a' },
    global: {
      provide: { httpClient: { get }, pluginSDK: { i18n: (key: string) => labels[key] || key }, pluginFrontendHost: { notify } },
      stubs: {
        VCard: pass, VCardTitle: pass, VCardText: pass, VCardActions: pass, VSpacer: pass,
        VAlert: pass, VList: pass, VListItemTitle: pass, VListItemSubtitle: pass, VChip: pass,
        VListItem: { template: '<div><slot /><slot name="append" /></div>' },
        VBtn: { props: ['disabled', 'loading'], emits: ['click'], template: '<button :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>' },
        VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
        VProgressLinear: { template: '<div data-test="loading" />' },
      },
    },
  })
  return { wrapper, notify }
}

describe('TensorBoard会话读取状态', () => {
  it('pending读取只显示加载，重复刷新不发送请求，成功后才显示空态', async () => {
    let resolve!: (value: unknown) => void
    const get = vi.fn((_url: string, _config?: Record<string, unknown>) => new Promise(yes => { resolve = yes }))
    const { wrapper } = harness(get)
    expect(wrapper.find('[data-test="loading"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('暂无 TensorBoard 会话')
    await wrapper.get('button[aria-label="刷新"]').trigger('click')
    expect(get).toHaveBeenCalledTimes(1)
    resolve([])
    await flushPromises()
    expect(wrapper.text()).toContain('暂无 TensorBoard 会话')
    wrapper.unmount()
  })

  it('切换任务后只展示当前会话和所有者', async () => {
    let resolve!: (value: unknown) => void
    const get = vi.fn().mockReturnValueOnce(new Promise(done => { resolve = done }))
      .mockResolvedValueOnce([{ id: 'new', status: 'active', proxy_path: 'new-path', owner_name: '开发者' }])
    const { wrapper } = harness(get)
    await wrapper.setProps({ runId: 'run-b' })
    await flushPromises()
    resolve([{ id: 'old', status: 'active', proxy_path: 'old-path' }])
    await flushPromises()
    expect(wrapper.text()).toContain('开发者')
    expect(wrapper.text()).toContain('new-path')
    expect(wrapper.text()).not.toContain('old-path')
    wrapper.unmount()
  })

  it('网络失败显示本地错误，实际重试后恢复空态', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('private upstream error')).mockResolvedValueOnce([])
    const { wrapper, notify } = harness(get)
    await flushPromises()
    expect(wrapper.text()).toContain('会话读取失败，请重试。')
    expect(wrapper.text()).not.toContain('暂无 TensorBoard 会话')
    expect(wrapper.text()).not.toContain('private upstream error')
    await wrapper.findAll('button').find(button => button.text() === '重试')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('暂无 TensorBoard 会话')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(notify).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('非数组响应作为读取失败处理', async () => {
    const { wrapper } = harness(vi.fn().mockResolvedValue({ rows: [] }))
    await flushPromises()
    expect(wrapper.text()).toContain('会话读取失败，请重试。')
    expect(wrapper.text()).not.toContain('暂无 TensorBoard 会话')
    wrapper.unmount()
  })

  it('刷新失败保留已读取的会话', async () => {
    const get = vi.fn().mockResolvedValueOnce([{ id: 'session-a', proxy_path: 'session-a-path', status: 'stopped', expires_at: null }]).mockRejectedValueOnce(new Error('offline'))
    const { wrapper } = harness(get)
    await flushPromises()
    await wrapper.get('button[aria-label="刷新"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('session-a-path')
    expect(wrapper.text()).toContain('会话读取失败，请重试。')
    expect(wrapper.text()).not.toContain('暂无 TensorBoard 会话')
    wrapper.unmount()
  })

  it('关闭详情中止会话列表读取', async () => {
    let resolve!: (value: unknown) => void
    const get = vi.fn((_url: string, _config?: Record<string, unknown>) => new Promise(yes => { resolve = yes }))
    const { wrapper, notify } = harness(get)
    const signal = get.mock.calls[0]![1]!.signal as AbortSignal
    wrapper.unmount()
    expect(signal.aborted).toBe(true)
    resolve([])
    await flushPromises()
    expect(notify).not.toHaveBeenCalled()
  })
})
