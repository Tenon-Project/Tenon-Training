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

vi.mock('@plugin/composables/useTrainingApi.ts', () => ({
  trainingApiErrorMessage: (_error: unknown, fallback: string) => fallback,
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

vi.mock('@plugin/composables/loadDatasetList.ts', () => ({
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

vi.mock('@plugin/composables/useDatasetFilePreview.ts', async () => {
  const actual = await vi.importActual<typeof import('@plugin/composables/useDatasetFilePreview.ts')>(
    '@plugin/composables/useDatasetFilePreview.ts',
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

import DatasetCardMarkdown from '@plugin/components/DatasetCardMarkdown.vue'
import DatasetRepoFilesBrowser from '@plugin/components/DatasetRepoFilesBrowser.vue'
import DatasetBranchesAndTagsPanel from '@plugin/components/DatasetBranchesAndTagsPanel.vue'
import { loadDatasetList } from '@plugin/composables/loadDatasetList.ts'
import TrainingDatasetList from '@plugin/TrainingDatasetList.vue'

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

  it('edits complete text at current branch HEAD and submits a new version without mutating the selected file', async () => {
    const viewer = defineComponent({ setup(_, { expose }) {
      expose({ editableText: 'nc: 2\r\n', canEditText: true, canAccessFile: true })
      return () => h('div', 'file preview')
    } })
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(DatasetRepoFilesBrowser, {
        projectId: 'proj-1', datasetId: 'ds-1', activeVersionId: 'ver-1',
        activeVersion: { id: 'ver-1', version: 'v1' }, versionOptions: [{ title: 'v1', value: 'ver-1' }],
        files: [{ path: 'data.yaml', type: 'file', mime_type: 'text/yaml', size_bytes: 7 }],
        canWrite: true, branchVerified: true, branchId: 'main-branch', headVersionId: 'ver-1',
      }) }),
    }), { global: { plugins: [makeVuetify()], stubs: {
      DatasetFileViewer: viewer,
      PluginCodeEditor: { props: ['modelValue', 'language'], template: '<textarea :data-language="language" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />' },
    } } })
    await flushPromises()
    await wrapper.find('.repo-files__row--item').trigger('click')
    await flushPromises()
    const browser = wrapper.findComponent(DatasetRepoFilesBrowser)
    const edit = wrapper.findAll('button').find(button => button.text() === '编辑')!
    expect(edit.attributes('disabled')).toBeUndefined()
    await edit.trigger('click')
    await flushPromises()
    expect(wrapper.find('.repo-files__main textarea').element.value).toBe('nc: 2\n')
    expect(wrapper.find('textarea').attributes('data-language')).toBe('yaml')
    expect(wrapper.find('.repo-files__side-tree').exists()).toBe(true)
    await wrapper.find('textarea').setValue('nc: 3\n')
    confirmMock.mockResolvedValueOnce(false)
    await wrapper.find('.repo-files__tree-root').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalled()
    expect(wrapper.find('textarea').element.value).toBe('nc: 3\n')
    apiPostMock.mockResolvedValueOnce({ id: 'ver-2', branch_id: 'main-branch', version: 'v2' })
    await wrapper.findAll('button').find(button => button.text() === '保存新版本')!.trigger('click')
    await flushPromises()
    expect(apiPostMock).toHaveBeenCalledWith(expect.stringContaining('/datasets/ds-1/versions/ver-1/edit-file'),
      { branch_id: 'main-branch', path: 'data.yaml', version: 'v2', content: 'nc: 3\r\n' })
    expect(browser.emitted('edited')?.[0]).toEqual([{ id: 'ver-2', branch_id: 'main-branch', version: 'v2' }, 'data.yaml'])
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

  it('空数据集页恢复外部导入任务，提交后重新读取，完成后刷新列表', async () => {
    vi.mocked(loadDatasetList).mockResolvedValueOnce([]).mockResolvedValueOnce([])
    const progress = defineComponent({
      props: ['projectId', 'submittedRunId', 'embedded'],
      emits: ['activity', 'completed'],
      mounted() { this.$emit('activity', true) },
      template: '<div>{{ projectId }} {{ submittedRunId }} 64%</div>',
    })
    const meta = { plugin_id: 'source', component_name: 'Runs', entry_file: 'Runs.vue',
      props: { external_import_progress: 'external' } }
    const loadComponent = vi.fn(async () => progress)
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(TrainingDatasetList, { active: true, embedded: true }) }),
    }), { global: {
      plugins: [makeVuetify()],
      provide: { pluginFrontendHost: { listComponents: async () => [meta,
        { ...meta, required_permission: 'denied', props: { external_import_progress: 'restricted' } }], loadComponent } },
      stubs: { DatasetImportDialog: true, DatasetUploadDialog: true, DatasetImportJobsPanel: true },
    } })
    await flushPromises()
    expect(loadComponent).toHaveBeenCalledTimes(1)
    expect(wrapper.getComponent(progress).text()).toContain('proj-1')
    expect(wrapper.find('.training-datasets__empty').exists()).toBe(false)
    wrapper.getComponent({ name: 'DatasetImportDialog' }).vm.$emit('imported', { provider: 'external', run_id: 'task-1' })
    await flushPromises()
    expect(wrapper.getComponent(progress).text()).toContain('task-1')
    wrapper.getComponent(progress).vm.$emit('completed')
    await flushPromises()
    expect(wrapper.findAll('.dataset-hub-card__name')).toHaveLength(2)
    wrapper.unmount()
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
    expect(wrapper.find('.training-datasets__count-chip').exists()).toBe(false)
    expect(wrapper.find('.training-datasets__heading').text()).toBe('数据集')

    // Toggle to Table View via segmented control.
    await wrapper.get('button[value="table"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('.training-datasets__hub-grid').exists()).toBe(false)
    expect(wrapper.find('.custom-datasets-table').exists()).toBe(true)
    expect(wrapper.find('.training-datasets__count-chip').exists()).toBe(false)
    expect(wrapper.find('.training-datasets__heading').text()).toBe('数据集')
    wrapper.unmount()
  })
})
