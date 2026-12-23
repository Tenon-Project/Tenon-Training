import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetImportSourcePanel from '@plugin/components/DatasetImportSourcePanel.vue'

const source = {
  provider: 'hf', repo_id: 'org/data', revision: 'main', resolved_revision: 'abc',
  imported_at: '2026-12-23T00:00:00Z', version: 'v1', run_id: 'job-1',
  source_url: 'https://huggingface.co/datasets/org/data', can_update: true,
  parameters: { repo_id: 'org/data', revision: 'main', dataset_name: 'old-name', version_label: '' },
}
function setup(get: ReturnType<typeof vi.fn>, extra = {}) {
  return mount(DatasetImportSourcePanel, {
    props: { projectId: 'p', datasetId: 'd', versionId: 'v', branchId: 'b', branchName: 'main', datasetName: 'Dataset', canWrite: true, versionNames: ['v1','v2'], ...extra },
    global: {
      provide: { httpClient: { get }, pluginFrontendHost: { hasPermission: () => true } },
      stubs: { VIcon: true, VBtn: { props: ['href','to'], template: '<button :data-href="href" :data-to="to"><slot /></button>' } },
    },
  })
}
describe('verified dataset import metadata panel', () => {
  it('shows trusted provenance and emits a target-bound update seed with unused version', async () => {
    const wrapper = setup(vi.fn(async () => source))
    await flushPromises()
    expect(wrapper.text()).toContain('Hugging Face')
    expect(wrapper.text()).toContain('org/data')
    expect(wrapper.find('[data-href="https://huggingface.co/datasets/org/data"]').exists()).toBe(true)
    await wrapper.findAll('button').find(b => b.text().includes('更新数据集'))!.trigger('click')
    expect(wrapper.emitted('update')![0][0]).toEqual({
      provider: 'hf', runId: 'job-1', parameters: { repo_id: 'org/data', revision: 'main', dataset_name: 'Dataset', version_label: 'v3' },
      target: { datasetId: 'd', versionId: 'v', branchId: 'b', branchName: 'main' },
    })
    wrapper.unmount()
  })
  it('does not render unverified sources or unsafe URL credentials', async () => {
    const get = vi.fn().mockResolvedValueOnce(null).mockResolvedValueOnce({ ...source, source_url: 'https://username:password@example.com/path?token=private', run_url: '//evil.example/path' })
    const wrapper = setup(get)
    await flushPromises()
    expect(wrapper.find('.dataset-origin').exists()).toBe(false)
    await wrapper.setProps({ versionId: 'other' })
    await flushPromises()
    expect(wrapper.find('.dataset-origin').exists()).toBe(true)
    expect(wrapper.findAll('[data-href]').length).toBe(0)
    expect(wrapper.findAll('[data-to]').length).toBe(0)
    expect(wrapper.text()).not.toContain('password')
    wrapper.unmount()
  })
  it('supports verified zero-branch legacy datasets without changing data before confirmation', async () => {
    const wrapper = setup(vi.fn(async () => ({ ...source, provider: 'cvat', requires_branch: true })), {
      branchId: '', branchName: '', allowBranchBootstrap: true,
    })
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text().includes('更新数据集'))!.trigger('click')
    expect((wrapper.emitted('update')![0][0] as any).target).toEqual({
      datasetId: 'd', versionId: 'v', branchId: '', branchName: 'main', bootstrapMain: true,
    })
    wrapper.unmount()
  })

  it('cannot update locked or historical versions', async () => {
    const wrapper = setup(vi.fn(async () => source), { branchLocked: true })
    await flushPromises()
    expect(wrapper.text()).not.toContain('更新数据集')
    await wrapper.setProps({ branchLocked: false, history: true })
    expect(wrapper.text()).not.toContain('更新数据集')
    wrapper.unmount()
  })
})
