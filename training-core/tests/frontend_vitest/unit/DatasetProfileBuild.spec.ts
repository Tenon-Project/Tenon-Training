import { flushPromises, shallowMount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetProfilePanel from '../../../frontend/DatasetProfilePanel.vue'

vi.mock('vue-router', () => ({ useRoute: () => ({ params: {} }), useRouter: () => ({ back: vi.fn() }) }))

const profile = (version: string, status: string, error = '') => ({
  id: 'profile-1', dataset_version_id: version, project_id: 'project-1',
  profile_hash: 'f'.repeat(64), summary_json: {}, schema_summary_json: {},
  columns_json: [], status, error_message: error, created_by_id: 1,
  created_at: '2026-10-07T00:00:00Z',
})

function panel(get: ReturnType<typeof vi.fn>, post = vi.fn()) {
  return shallowMount(DatasetProfilePanel, {
    props: { datasetId: 'dataset-1', versionId: 'version-1', versionLabel: 'v1', canWrite: true },
    global: {
      provide: { httpClient: { get, post }, pluginSDK: { i18n: (key: string) => key }, pluginFrontendHost: { notify: vi.fn() } },
      stubs: {
        VContainer: { template: '<main><slot /></main>' },
        VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
        VChip: { template: '<span><slot /></span>' },
        VAlert: { template: '<aside role="alert"><slot /></aside>' },
        VProgressCircular: { template: '<div />' },
        VIcon: { template: '<i />' },
        VDataTable: { name: 'VDataTable', props: ['items'], template: '<div />' },
      },
    },
  })
}

describe('dataset profile build polling', () => {
  it('keeps polling while the build is pending and stops on a terminal status', async () => {
    vi.useFakeTimers()
    try {
      const get = vi.fn()
        .mockResolvedValueOnce({ status: 1, data: null })                       // 初始加载
        .mockResolvedValueOnce({ status: 1, data: profile('version-1', 'pending') }) // 轮询 1：仍 pending
        .mockResolvedValueOnce({ status: 1, data: profile('version-1', 'completed') }) // 轮询 2：完成
        .mockResolvedValue({ status: 1, data: profile('version-1', 'completed') })
      const post = vi.fn().mockResolvedValue({ status: 1, data: { profile_id: 'profile-1', status: 'pending' } })
      const wrapper = panel(get, post)
      await flushPromises()
      const build = wrapper.findAll('button').find(button => button.text() === '构建画像')
      expect(build).toBeDefined()
      await build?.trigger('click')
      await flushPromises()
      // 提交后先立即拉取一次（此时 pending），再按 2.5s 间隔继续
      expect(get).toHaveBeenCalledTimes(2)
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(get).toHaveBeenCalledTimes(3)
      // 状态 chip 展示终态（statusLabel 走 fallback 文案）
      expect(wrapper.text()).toContain('completed')
      // 终态后不再轮询
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(get).toHaveBeenCalledTimes(3)
      wrapper.unmount()
    } finally { vi.useRealTimers() }
  })

  it('shows the failure reason of the latest profile after polling', async () => {
    vi.useFakeTimers()
    try {
      const get = vi.fn()
        .mockResolvedValueOnce({ status: 1, data: null })
        .mockResolvedValue({ status: 1, data: profile('version-1', 'failed', '列推断失败：unhashable type: list') })
      const post = vi.fn().mockResolvedValue({ status: 1, data: { profile_id: 'profile-1', status: 'pending' } })
      const wrapper = panel(get, post)
      await flushPromises()
      await wrapper.findAll('button').find(button => button.text() === '构建画像')?.trigger('click')
      await flushPromises()
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      // 最新 failed 行的错误消息展示给用户（而非停留在旧状态）
      expect(wrapper.text()).toContain('列推断失败：unhashable type: list')
      // failed 为终态，轮询停止
      expect(get).toHaveBeenCalledTimes(2)
      await vi.advanceTimersByTimeAsync(2500)
      await flushPromises()
      expect(get).toHaveBeenCalledTimes(2)
      wrapper.unmount()
    } finally { vi.useRealTimers() }
  })

  it('stops the build poll when the panel unmounts', async () => {
    vi.useFakeTimers()
    try {
      const get = vi.fn().mockResolvedValue({ status: 1, data: profile('version-1', 'pending') })
      const post = vi.fn().mockResolvedValue({ status: 1, data: { profile_id: 'profile-1', status: 'pending' } })
      const wrapper = panel(get, post)
      await flushPromises()
      await wrapper.findAll('button').find(button => button.text() === '构建画像')?.trigger('click')
      await flushPromises()
      // 提交后立即拉取一次（get#2，pending），卸载后定时器被清理
      expect(get).toHaveBeenCalledTimes(2)
      wrapper.unmount()
      await vi.advanceTimersByTimeAsync(2500)
      expect(get).toHaveBeenCalledTimes(2)
    } finally { vi.useRealTimers() }
  })
})
