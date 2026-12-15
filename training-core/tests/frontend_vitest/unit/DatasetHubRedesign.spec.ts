import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

const confirmMock = vi.fn<() => Promise<boolean>>(async () => true)
const apiGetMock = vi.fn(async () => ({ list: [] }))
const apiPostMock = vi.fn(async () => ({}))
const showSuccessMock = vi.fn()
const showErrorMock = vi.fn()
const routerPushMock = vi.fn()
let permissionSet = new Set<string>([
  'plugin.training-core.dataset.read',
  'plugin.training-core.dataset.write',
  'plugin.training-core.dataset.admin',
  'plugin.training-core.dataset.governance.read',
])

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { projectId: 'proj-1', id: 'ds-1' }, query: {} }),
  useRouter: () => ({ push: routerPushMock }),
}))

vi.mock('../../../frontend/composables/useTrainingApi.ts', () => ({
  useTrainingApi: () => ({
    httpClient: { get: apiGetMock, post: apiPostMock },
    apiCall: async <T>(fn: (client: { get: typeof apiGetMock; post: typeof apiPostMock; put: typeof apiPostMock; delete: typeof apiPostMock }) => Promise<T>) =>
      fn({ get: apiGetMock, post: apiPostMock, put: apiPostMock, delete: apiPostMock }),
    confirm: confirmMock,
    hasPermission: (perm: string) => permissionSet.has(perm),
    showSuccess: showSuccessMock,
    showError: showErrorMock,
    notify: vi.fn(),
    loading: { value: false },
  }),
}))

vi.mock('../../../frontend/composables/loadDatasetList.ts', () => ({
  loadDatasetList: vi.fn(async () => [
    {
      id: 'ds-1',
      project_id: 'proj-1',
      name: 'alpha-vision',
      archived: false,
      default_branch_id: 'b-main',
      default_branch_name: 'main',
      latest_version_id: 'v-1',
      latest_version: 'v1',
      latest_file_count: 12,
      latest_size_bytes: 1024,
      version_count: 1,
      referenced_job_count: 2,
      governance: { schema: 'passed', profile: 'passed', quality: 'passed' },
      updated_at: '2026-10-01T00:00:00Z',
      created_at: '2026-10-01T00:00:00Z',
    },
    {
      id: 'ds-2',
      project_id: 'proj-1',
      name: 'beta-audio',
      archived: false,
      default_branch_id: 'b-main-2',
      default_branch_name: 'main',
      latest_version_id: 'v-2',
      latest_version: 'v5',
      latest_file_count: 40,
      latest_size_bytes: 4096,
      version_count: 5,
      referenced_job_count: 1,
      governance: { schema: 'attention', profile: 'pending', quality: 'passed' },
      updated_at: '2026-11-01T00:00:00Z',
      created_at: '2026-11-01T00:00:00Z',
    },
  ]),
}))

vi.mock('../../../frontend/composables/useDatasetFilePreview.ts', async () => {
  const actual = await vi.importActual<typeof import('../../../frontend/composables/useDatasetFilePreview.ts')>(
    '../../../frontend/composables/useDatasetFilePreview.ts',
  )
  return {
    ...actual,
    fetchDatasetFileBlob: vi.fn(async (_client: unknown, _p: string, _d: string, _v: string, path: string) => ({
      blob: new Blob([`# Folder Header for ${path}\n\nReady to train.`], { type: 'text/markdown' }),
      contentType: 'text/markdown',
      resolvedUrl: 'https://example.invalid/readme',
    })),
  }
})

import DatasetCardMarkdown from '../../../frontend/components/DatasetCardMarkdown.vue'
import DatasetRepoFilesBrowser from '../../../frontend/components/DatasetRepoFilesBrowser.vue'
import DatasetBranchesAndTagsPanel from '../../../frontend/components/DatasetBranchesAndTagsPanel.vue'
import TrainingDatasetList from '../../../frontend/TrainingDatasetList.vue'

function makeVuetify() {
  return createVuetify({ components, defaults: { VMenu: { attach: true, transition: false } } })
}

beforeAll(() => {
  vi.stubGlobal('visualViewport', undefined)
  if (typeof globalThis.ResizeObserver === 'undefined') {
    vi.stubGlobal('ResizeObserver', class {
      observe() {}
      disconnect() {}
    })
  }
})

afterAll(() => {
  vi.unstubAllGlobals()
})

afterEach(() => {
  vi.clearAllMocks()
})

describe('Dataset Hub Redesign Components', () => {
  it('DatasetCardMarkdown renders frontmatter chips & blocks without v-html XSS execution', async () => {
    const source = [
      '---',
      'license: mit',
      '---',
      '# Vision <script>alert(1)</script>',
      '',
      'Click [bad](javascript:alert(1)) or [ok](https://example.com).',
    ].join('\n')
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(DatasetCardMarkdown, { source }) }),
    }), { global: { plugins: [makeVuetify()] } })
    await flushPromises()

    expect(wrapper.find('.dataset-card-md__meta').text()).toContain('license')
    expect(wrapper.find('.dataset-card-md__meta').text()).toContain('mit')
    expect(wrapper.find('script').exists()).toBe(false)
    expect(wrapper.findAll('a').map(a => a.attributes('href'))).toEqual(['https://example.com'])
    wrapper.unmount()
  })

  it('DatasetRepoFilesBrowser drills into folders, loads folder README, and selects files', async () => {
    const files = [
      { path: 'train/sample.csv', type: 'file' as const, size_bytes: 120, mime_type: 'text/csv' },
      { path: 'train/README.md', type: 'file' as const, size_bytes: 64, mime_type: 'text/markdown' },
      { path: 'README.md', type: 'file' as const, size_bytes: 80, mime_type: 'text/markdown' },
    ]
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(DatasetRepoFilesBrowser, {
          projectId: 'proj-1',
          datasetId: 'ds-1',
          activeVersionId: 'ver-1',
          activeVersion: { id: 'ver-1', version: 'v1', created_by_name: 'alice', content_hash: 'abcdef123456' },
          versionOptions: [{ title: 'v1', value: 'ver-1' }],
          files,
        }),
      }),
    }), {
      global: {
        plugins: [makeVuetify()],
        stubs: { DatasetFileTree: true, DatasetFileViewer: true },
      },
    })
    await flushPromises()

    // Root lists directory "train" and file "README.md", and renders root README.
    const rowNames = wrapper.findAll('.repo-files__entry-label').map(b => b.text())
    expect(rowNames).toEqual(['train', 'README.md'])
    expect(wrapper.find('.dataset-card-md__h1').text()).toContain('Folder Header for README.md')

    // Entering "train" shows train/sample.csv and loads train/README.md.
    await wrapper.find('.repo-files__row--item').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.repo-files__entry-label').map(b => b.text())).toEqual(['README.md', 'sample.csv'])
    expect(wrapper.find('.dataset-card-md__h1').text()).toContain('Folder Header for train/README.md')

    // Go-to-file search surfaces files across folders cleanly.
    const searchField = wrapper.findAllComponents(components.VTextField).find(w => w.classes('repo-files__search')) ?? wrapper.getComponent(components.VTextField)
    searchField.vm.$emit('update:modelValue', 'sample')
    await flushPromises()
    expect(wrapper.find('.repo-files__entry-label').text()).toBe('train/sample.csv')
    wrapper.unmount()
  })

  it('DatasetBranchesAndTagsPanel enforces write/admin gates and routes deletes through host confirm', async () => {
    const props = {
      datasetId: 'ds-1',
      defaultBranchId: 'b-main',
      branches: [
        { id: 'b-main', name: 'main', head_version_id: 'v-1', is_locked: false },
        { id: 'b-dev', name: 'dev', head_version_id: 'v-1', is_locked: false },
      ],
      tags: [{ id: 'tag-1', name: 'v1.0', version_id: 'v-1', is_locked: false }],
      versions: [{ id: 'v-1', version: 'v1' }],
      canWrite: false,
      canAdmin: false,
    }

    const readOnly = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(DatasetBranchesAndTagsPanel, props) }),
    }), { global: { plugins: [makeVuetify()] } })
    await flushPromises()
    expect(readOnly.text()).not.toContain('新建分支')
    expect(readOnly.text()).not.toContain('新建标签')
    expect(readOnly.text()).not.toContain('锁定')
    readOnly.unmount()

    const adminWrapper = mount(defineComponent({
      render: () => h(components.VApp, null, {
        default: () => h(DatasetBranchesAndTagsPanel, { ...props, canWrite: true, canAdmin: true }),
      }),
    }), { global: { plugins: [makeVuetify()] } })
    await flushPromises()
    expect(adminWrapper.text()).toContain('新建分支')
    expect(adminWrapper.text()).toContain('锁定')

    // Cancel confirmation aborts deletion API call.
    confirmMock.mockResolvedValueOnce(false)
    const devRow = adminWrapper.findAll('.refs-row').find(row => row.text().includes('dev'))!
    const deleteBtns = devRow.findAll('button')
    await deleteBtns[deleteBtns.length - 1].trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(1)
    expect(apiPostMock).not.toHaveBeenCalled()

    // Accepting confirmation executes branch delete endpoint.
    confirmMock.mockResolvedValueOnce(true)
    await deleteBtns[deleteBtns.length - 1].trigger('click')
    await flushPromises()
    expect(apiPostMock).toHaveBeenCalledWith(expect.stringContaining('/branches/b-dev/delete'), {})
    adminWrapper.unmount()
  })

  it('TrainingDatasetList renders Hub Cards by default and toggles to expandable table view', async () => {
    permissionSet = new Set([
      'plugin.training-core.dataset.read',
      'plugin.training-core.dataset.write',
      'plugin.training-core.dataset.governance.read',
    ])
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(TrainingDatasetList, { active: true }) }),
    }), {
      global: {
        plugins: [makeVuetify()],
        stubs: {
          DatasetVersions: true,
          DatasetUploadDialog: defineComponent({
            name: 'DatasetUploadDialog',
            props: ['modelValue', 'projectId', 'dataset', 'canWrite'],
            template: '<div />',
          }),
        },
      },
    })
    await flushPromises()

    // Sorted by recent updated_at by default -> beta-audio (2026-11-01) first, alpha-vision (2026-10-01) second.
    const cardNames = wrapper.findAll('.dataset-hub-card__name').map(n => n.text())
    expect(cardNames).toEqual(['beta-audio', 'alpha-vision'])

    // Toggle to Table View via segmented control.
    await wrapper.get('button[value="table"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('.training-datasets__hub-grid').exists()).toBe(false)
    expect(wrapper.find('.custom-datasets-table').exists()).toBe(true)
    wrapper.unmount()
  })
})
