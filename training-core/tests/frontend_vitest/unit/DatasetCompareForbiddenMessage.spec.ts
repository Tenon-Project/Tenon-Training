import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'

vi.mock('vue-router', () => ({
  useRoute: () => ({
    params: { datasetId: 'ds-1' },
    path: '/plugins/training-core/datasets/ds-1',
    query: {},
    fullPath: '/plugins/training-core/datasets/ds-1',
    hash: '',
  }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

let apiCallImpl: (fn: (client: { get: unknown; post: unknown; put: unknown; delete: unknown }) => Promise<unknown>) => Promise<unknown> =
  async () => ({})

vi.mock('../../../frontend/composables/useTrainingApi.ts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../frontend/composables/useTrainingApi.ts')>()
  return {
    ...actual,
    useTrainingApi: () => ({
      apiCall: (fn: (client: { get: unknown; post: unknown; put: unknown; delete: unknown }) => Promise<unknown>) => apiCallImpl(fn),
      showSuccess: vi.fn(),
      showError: vi.fn(),
      hasPermission: () => true,
      httpClient: null,
    }),
  }
})

import DatasetCompare from '../../../frontend/DatasetCompare.vue'

const pass = { template: '<div><slot /><slot name="prepend" /><slot name="append" /></div>' }

function mountCompare(impl: typeof apiCallImpl) {
  apiCallImpl = impl
  return mount(DatasetCompare, {
    global: {
      provide: {
        pluginSDK: { i18n: (key: string) => key },
        pluginFrontendHost: { notify: vi.fn() },
        httpClient: null,
      },
      stubs: {
        VContainer: pass,
        VAlert: pass,
        VBtn: { props: ['icon', 'size', 'variant'], template: '<button><slot /></button>' },
        DatasetVersionDiff: true,
      },
    },
  })
}

describe('Dataset 对比页 403 错误文案（U-14 回归）', () => {
  it('读取被拒（403）时显示无权访问，而不是泛化加载失败', async () => {
    apiCallImpl = async () => {
      throw Object.assign(new Error('forbidden'), { response: { status: 403 } })
    }
    const wrapper = mountCompare(apiCallImpl)
    await flushPromises()
    expect(wrapper.text()).toContain('无权访问该数据集。')
    expect(wrapper.text()).not.toContain('数据集读取失败。')
    wrapper.unmount()
  })

  it('非 403 失败仍显示泛化加载失败', async () => {
    apiCallImpl = async () => {
      throw Object.assign(new Error('boom'), { response: { status: 500 } })
    }
    const wrapper = mountCompare(apiCallImpl)
    await flushPromises()
    expect(wrapper.text()).toContain('数据集读取失败。')
    expect(wrapper.text()).not.toContain('无权访问该数据集。')
    wrapper.unmount()
  })
})
