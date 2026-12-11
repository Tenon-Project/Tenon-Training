import { flushPromises, shallowMount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetSchemaPanel from '../../../frontend/DatasetSchemaPanel.vue'

vi.mock('vue-router', () => ({ useRoute: () => ({ params: {} }), useRouter: () => ({ back: vi.fn() }) }))

const schema = (version: string) => ({ id: 'schema-1', dataset_version_id: version, project_id: 'project-1', schema_hash: 'f'.repeat(64), fields_json: [], inferred: false, source_profile_id: null, created_by_id: 1, created_at: '2026-10-07T00:00:00Z' })

function panel(get: ReturnType<typeof vi.fn>, post = vi.fn()) {
  return shallowMount(DatasetSchemaPanel, {
    props: { datasetId: 'dataset-1', versionId: 'version-1', canWrite: true },
    global: {
      provide: { httpClient: { get, post }, pluginSDK: { i18n: (key: string) => key }, pluginFrontendHost: { notify: vi.fn() } },
      stubs: {
        VContainer: { template: '<main><slot /></main>' }, VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
        VCard: { template: '<section><slot /></section>' }, VCardTitle: { template: '<h3><slot /></h3>' }, VCardText: { template: '<div><slot /></div>' },
        VAlert: { template: '<aside role="alert"><slot /></aside>' }, VDataTable: { name: 'VDataTable', props: ['items'], template: '<div />' },
      },
    },
  })
}

describe('dataset schema request lifecycle', () => {
  it('does not let an old version response replace the new version', async () => {
    let resolve!: (value: unknown) => void
    const latest = { ...schema('version-2'), fields_json: [{ name: 'latest', type: 'string', nullable: false }] }
    const get = vi.fn().mockReturnValueOnce(new Promise(yes => { resolve = yes })).mockResolvedValueOnce({ status: 1, data: latest })
    const wrapper = panel(get)
    await wrapper.setProps({ versionId: 'version-2' })
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'VDataTable' }).props('items')).toEqual(latest.fields_json)
    resolve({ status: 1, data: { ...schema('version-1'), unexpected: true } })
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'VDataTable' }).props('items')).toEqual(latest.fields_json)
    expect(get).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })
  it('shows malformed response errors and allows a genuine retry', async () => {
    const get = vi.fn().mockResolvedValueOnce({ status: 1, data: {} }).mockResolvedValueOnce({ status: 1, data: null })
    const wrapper = panel(get)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('数据结构加载失败')
    const retry = wrapper.findAll('button').find(button => button.text() === '重试')
    await retry?.trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂无数据结构')
    wrapper.unmount()
  })
  it('cancels inference refresh after the panel unmounts', async () => {
    vi.useFakeTimers()
    try {
      const get = vi.fn().mockResolvedValue({ status: 1, data: null })
      const post = vi.fn().mockResolvedValue({ status: 1, data: { status: 'pending' } })
      const wrapper = panel(get, post)
      await flushPromises()
      const infer = wrapper.findAll('button').find(button => button.text() === '自动识别结构')
      expect(infer).toBeDefined()
      await infer?.trigger('click')
      await flushPromises()
      wrapper.unmount()
      await vi.advanceTimersByTimeAsync(3000)
      expect(get).toHaveBeenCalledTimes(1)
    } finally { vi.useRealTimers() }
  })
  it('keeps polling after inference until the schema appears, then stops', async () => {
    vi.useFakeTimers()
    try {
      const found = { ...schema('version-1'), fields_json: [{ name: 'label', type: 'int64', nullable: false }] }
      const get = vi.fn()
        .mockResolvedValueOnce({ status: 1, data: null })   // 初始加载
        .mockResolvedValueOnce({ status: 1, data: null })   // 轮询 1：未出现
        .mockResolvedValue({ status: 1, data: found })      // 轮询 2：出现
      const post = vi.fn().mockResolvedValue({ status: 1, data: { status: 'pending' } })
      const wrapper = panel(get, post)
      await flushPromises()
      await wrapper.findAll('button').find(button => button.text() === '自动识别结构')?.trigger('click')
      await flushPromises()
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      expect(get).toHaveBeenCalledTimes(2)
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      expect(get).toHaveBeenCalledTimes(3)
      expect(wrapper.findComponent({ name: 'VDataTable' }).props('items')).toEqual(found.fields_json)
      // 终态后不再轮询
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      expect(get).toHaveBeenCalledTimes(3)
      wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
  it('stops inference polling at the bounded attempt limit', async () => {
    vi.useFakeTimers()
    try {
      const get = vi.fn().mockResolvedValue({ status: 1, data: null })
      const post = vi.fn().mockResolvedValue({ status: 1, data: { status: 'pending' } })
      const wrapper = panel(get, post)
      await flushPromises()
      await wrapper.findAll('button').find(button => button.text() === '自动识别结构')?.trigger('click')
      await flushPromises()
      for (let i = 0; i < 121; i++) {
        await vi.advanceTimersByTimeAsync(3000)
        await flushPromises()
      }
      // 初始加载 1 次 + 有界轮询 120 次封顶，第 121 次推进不再触发
      expect(get).toHaveBeenCalledTimes(121)
      wrapper.unmount()
    } finally { vi.useRealTimers() }
  })
})
