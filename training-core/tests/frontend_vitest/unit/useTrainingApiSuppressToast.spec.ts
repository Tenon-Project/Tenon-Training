import { mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useTrainingApi } from '../../../frontend/composables/useTrainingApi.ts'

function harness(post: ReturnType<typeof vi.fn>) {
  let api!: ReturnType<typeof useTrainingApi>
  const wrapper = mount(defineComponent({
    setup() {
      api = useTrainingApi()
      return () => h('div')
    },
  }), {
    global: {
      provide: {
        httpClient: { post, get: vi.fn(), put: vi.fn(), delete: vi.fn() },
        pluginFrontendHost: { notify: vi.fn() },
      },
    },
  })
  return { api, wrapper }
}

describe('useTrainingApi silent error toast suppression', () => {
  it('adds suppressErrorToast for silent apiCall requests only', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { ok: true } })
    const { api, wrapper } = harness(post)

    await api.apiCall(client => client.post('/x', {}, { headers: { a: 'b' } }), { silent: true })
    expect(post.mock.calls[0][2]).toEqual({ headers: { a: 'b' }, suppressErrorToast: true })

    await api.apiCall(client => client.post('/y', {}))
    expect(post.mock.calls[1][2]).toBeUndefined()

    wrapper.unmount()
  })
})
