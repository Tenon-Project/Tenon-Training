import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'

const BR_MAIN = '22222222-2222-4222-8222-222222222222'
const BR_EXP = '44444444-4444-4444-8444-444444444444'
const VER_MAIN = '11111111-1111-4111-8111-111111111111'
const VER_EXP = '55555555-5555-4555-8555-555555555555'
const VER_WEB = '33333333-3333-4333-8333-333333333333'

const routeState = {
  params: { datasetId: 'ds-1' },
  path: '/plugins/training-core/datasets/ds-1/resources',
  query: { projectId: 'p1', versionId: VER_WEB } as Record<string, unknown>,
  fullPath: '/plugins/training-core/datasets/ds-1/resources?projectId=p1',
  hash: '',
}

const versionRows = [
  { id: VER_MAIN, version: 'v3', project_id: 'p1', dataset_id: 'ds-1', branch_id: BR_MAIN },
  { id: VER_EXP, version: 'v5', project_id: 'p1', dataset_id: 'ds-1', branch_id: BR_EXP },
  // Web 直传版本：branch_id 为空串
  { id: VER_WEB, version: 'v9-a211', project_id: 'p1', dataset_id: 'ds-1', branch_id: '' },
]

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: vi.fn(), back: vi.fn(), replace: vi.fn() }),
}))

vi.mock('vuetify', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vuetify')>()
  return { ...actual, useDisplay: () => ({ width: ref(1440) }) }
})

vi.mock('@tenon/plugin-ui', () => ({}))

vi.mock('../../../frontend/composables/useTrainingApi.ts', () => ({
  useTrainingApi: () => ({
    apiCall: (fn: (client: { get: (url: string, config?: { params?: Record<string, unknown> }) => Promise<unknown> }) => Promise<unknown>) =>
      fn({
        get: vi.fn(async (url: string, config?: { params?: Record<string, unknown> }) => {
          if (config?.params && (config.params.recursive !== undefined || config.params.prefix !== undefined)) {
            return { list: [], prefix: '', recursive: false }
          }
          if (url.includes('/versions') && !/versions\/[0-9a-f-]{36}/.test(url)) {
            return { list: versionRows, maxPage: 1, currentPage: 1 }
          }
          if (url.includes('/branches')) {
            return {
              list: [
                { id: BR_MAIN, name: 'main', head_version_id: VER_MAIN },
                { id: BR_EXP, name: 'exp-x', head_version_id: VER_EXP },
              ],
            }
          }
          return {
            id: 'ds-1', project_id: 'p1', name: 'a21',
            default_branch: { id: BR_MAIN, name: 'main', head_version_id: VER_MAIN },
          }
        }),
        post: vi.fn(), put: vi.fn(), delete: vi.fn(),
      }),
    showSuccess: vi.fn(),
    showError: vi.fn(),
    hasPermission: () => true,
    httpClient: null,
  }),
}))

import DatasetResourceExplorer from '../../../frontend/DatasetResourceExplorer.vue'
import { createVuetify } from 'vuetify'

function mountExplorer() {
  const fileTreeStub = defineComponent({
    name: 'DatasetFileTree',
    template: '<div />',
    setup() {
      const refresh = vi.fn()
      return { refresh }
    },
  })
  return mount(DatasetResourceExplorer, {
    global: {
      plugins: [createVuetify()],
      provide: { pluginSDK: { i18n: (key: string) => key }, pluginFrontendHost: { notify: vi.fn() }, httpClient: null },
      stubs: { DatasetFileTree: fileTreeStub, DatasetResourcePreviewPanel: true, VNavigationDrawer: true },
    },
  })
}

type ExplorerVm = {
  versionItems: Array<{ id: string; title: string }>
  selectedVersionId: string
  selectedBranchId: string
}

describe('资源页版本作用域（E43 回归）', () => {
  beforeEach(() => {
    routeState.query = { projectId: 'p1', versionId: VER_WEB }
  })

  it('无分支的 Web 直传版本在默认分支下可见，且深链 versionId 被保留', async () => {
    const wrapper = mountExplorer()
    await flushPromises()
    await flushPromises()

    const vm = wrapper.vm as unknown as ExplorerVm
    expect(vm.selectedBranchId).toBe(BR_MAIN)
    expect(vm.selectedVersionId).toBe(VER_WEB)
    const ids = vm.versionItems.map(item => item.id)
    expect(ids).toContain(VER_MAIN)
    expect(ids).toContain(VER_WEB)
    expect(ids).not.toContain(VER_EXP)
    wrapper.unmount()
  })

  it('非默认分支作用域不显示无分支版本', async () => {
    routeState.query = { projectId: 'p1', versionId: VER_EXP }
    const wrapper = mountExplorer()
    await flushPromises()
    await flushPromises()

    const vm = wrapper.vm as unknown as ExplorerVm
    expect(vm.selectedBranchId).toBe(BR_EXP)
    expect(vm.selectedVersionId).toBe(VER_EXP)
    const ids = vm.versionItems.map(item => item.id)
    expect(ids).toEqual([VER_EXP])
    wrapper.unmount()
  })
})
