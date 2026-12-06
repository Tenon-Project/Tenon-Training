import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useDatasetIndexRefresh } from '../../../frontend/composables/useDatasetIndexRefresh.ts'
import type { useTrainingApi } from '../../../frontend/composables/useTrainingApi.ts'

function harness(get = vi.fn()) {
  const project = ref('project-1')
  const active = ref(true)
  const refresh = vi.fn(async () => {})
  const apiCall: ReturnType<typeof useTrainingApi>['apiCall'] = async fn => fn({ get, post: vi.fn(), put: vi.fn(), delete: vi.fn() })
  let indexing!: ReturnType<typeof useDatasetIndexRefresh>
  const wrapper = mount(defineComponent({ setup() {
    indexing = useDatasetIndexRefresh(apiCall, project, active, refresh)
    return () => null
  } }))
  return { indexing, wrapper, get, refresh, project, active }
}
const upload = { id: 'version-1', dataset_id: 'dataset-1', index_expected_files: 3 }

describe('dataset index completion refresh', () => {
  beforeEach(() => { vi.useFakeTimers(); Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' }) })
  afterEach(() => { vi.useRealTimers() })
  it('keeps indexing visible until all files are indexed, then refreshes once and stops', async () => {
    const h = harness(vi.fn().mockResolvedValueOnce({ latest_version_id: 'version-1', latest_file_count: 0 })
      .mockResolvedValue({ latest_version_id: 'version-1', latest_file_count: 3 }))
    h.indexing.track(upload)
    await flushPromises()
    expect(h.indexing.isPending('dataset-1')).toBe(true)
    expect(h.refresh).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1000)
    expect(h.indexing.isPending('dataset-1')).toBe(false)
    expect(h.refresh).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(60000)
    expect(h.get).toHaveBeenCalledTimes(2)
    h.wrapper.unmount()
  })
  it('aborts hidden panels and discards their late response before resuming', async () => {
    let resolve!: (value: unknown) => void
    const h = harness(vi.fn().mockImplementationOnce(() => new Promise(r => { resolve = r }))
      .mockResolvedValue({ latest_version_id: 'version-1', latest_file_count: 3 }))
    h.indexing.track(upload)
    h.active.value = false
    await flushPromises()
    expect(h.get.mock.calls[0][1].signal.aborted).toBe(true)
    resolve({ latest_version_id: 'version-1', latest_file_count: 3 })
    await flushPromises()
    expect(h.refresh).not.toHaveBeenCalled()
    h.active.value = true
    await flushPromises()
    expect(h.refresh).toHaveBeenCalledTimes(1)
    h.wrapper.unmount()
  })
  it('clears old project state and cancels requests when unmounted', async () => {
    const h = harness(vi.fn(() => new Promise(() => {})))
    h.indexing.track(upload)
    h.project.value = 'project-2'
    await flushPromises()
    expect(h.indexing.isPending('dataset-1')).toBe(false)
    expect(h.get.mock.calls[0][1].signal.aborted).toBe(true)
    h.wrapper.unmount()
    await vi.advanceTimersByTimeAsync(60000)
    expect(h.get).toHaveBeenCalledTimes(1)
  })
  it('does not accept another version as completion and bounds waiting', async () => {
    const h = harness(vi.fn().mockResolvedValue({ latest_version_id: 'other-version', latest_file_count: 3 }))
    h.indexing.track(upload)
    await flushPromises()
    expect(h.indexing.isPending('dataset-1')).toBe(true)
    vi.setSystemTime(Date.now() + 600001)
    await vi.advanceTimersByTimeAsync(1000)
    expect(h.indexing.failed.value).toBe(true)
    expect(h.refresh).not.toHaveBeenCalled()
    expect(h.indexing.isPending('dataset-1')).toBe(false)
    h.wrapper.unmount()
  })
})
