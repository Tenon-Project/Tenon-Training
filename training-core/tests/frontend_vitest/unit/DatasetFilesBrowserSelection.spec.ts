import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetRepoFilesBrowser from '@plugin/components/DatasetRepoFilesBrowser.vue'

const fileEntry = {
  path: 'probe.txt',
  type: 'file' as const,
  size_bytes: 84,
  blob_hash: 'f2b99aa5250752f34aa5b5efd3892fb4be7c2cc3fd1c0b963769f1c26bcd9e26',
  mime_type: 'text/plain',
  created_at: '2026-11-20T22:03:03.838418+00:00',
}
const otherFile = { ...fileEntry, path: 'other/nested.txt' }

function renderBrowser() {
  return mount(DatasetRepoFilesBrowser, {
    props: {
      projectId: 'p',
      datasetId: 'd',
      activeVersionId: 'v1',
      activeVersion: { id: 'v1', version: 'v1' },
      versionOptions: [],
      files: [fileEntry, otherFile],
    },
    global: {
      stubs: {
        VBtn: { template: '<button><slot /></button>' },
        VIcon: { template: '<i />' },
        VSelect: { template: '<select />' },
        VTextField: { template: '<input />' },
        VProgressLinear: { template: '<div />' },
        DatasetCardMarkdown: { template: '<div />' },
        DatasetFileViewer: {
          props: ['filePath'],
          template: '<div class="viewer">{{ filePath }}</div>',
        },
      },
      provide: { httpClient: { get: vi.fn().mockResolvedValue({}) }, t: (key: string) => key },
    },
  })
}

describe('Dataset repo files browser selection', () => {
  it('preserves an open file while the inline tree expands, collapses and refreshes in the same scope', async () => {
    const wrapper = renderBrowser()
    await flushPromises()
    await wrapper.get('[data-tree-path="probe.txt"] .repo-files__tree-name').trigger('click')
    await flushPromises()
    expect(wrapper.get('.viewer').text()).toBe('probe.txt')
    expect(wrapper.get('[data-tree-path="probe.txt"] .repo-files__tree-name').attributes('aria-current')).toBe('true')

    const toggle = wrapper.get('[data-tree-path="other/"] .repo-files__tree-toggle')
    await toggle.trigger('click')
    expect(wrapper.get('[data-tree-path="other/nested.txt"]').exists()).toBe(true)
    expect(wrapper.get('.viewer').text()).toBe('probe.txt')
    await toggle.trigger('click')
    expect(wrapper.find('[data-tree-path="other/nested.txt"]').exists()).toBe(false)
    expect(wrapper.get('.viewer').text()).toBe('probe.txt')
    await wrapper.setProps({ files: [{ ...fileEntry }, { ...otherFile }] })
    await flushPromises()
    expect(wrapper.get('.viewer').text()).toBe('probe.txt')
    await wrapper.get('[data-tree-path="probe.txt"] .repo-files__tree-name').trigger('click')
    expect(wrapper.get('.viewer').text()).toBe('probe.txt')
    wrapper.unmount()
  })

  it('closes the open file only on an actual directory navigation and opens the nested file', async () => {
    const wrapper = renderBrowser()
    await flushPromises()
    await wrapper.get('[data-tree-path="probe.txt"] .repo-files__tree-name').trigger('click')
    expect(wrapper.get('.viewer').text()).toBe('probe.txt')
    await wrapper.get('[data-tree-path="other/"] .repo-files__tree-name').trigger('click')
    await flushPromises()
    expect(wrapper.find('.viewer').exists()).toBe(false)
    expect(wrapper.get('[data-tree-path="other/"] .repo-files__tree-name').attributes('aria-current')).toBe('true')
    await wrapper.get('[data-tree-path="other/nested.txt"] .repo-files__tree-name').trigger('click')
    expect(wrapper.get('.viewer').text()).toBe('other/nested.txt')
    wrapper.unmount()
  })
})
