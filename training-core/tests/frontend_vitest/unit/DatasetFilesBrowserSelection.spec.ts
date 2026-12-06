import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetRepoFilesBrowser from '../../../frontend/components/DatasetRepoFilesBrowser.vue'

/**
 * 数据集详情「文件与预览」浏览器的选中保持回归测试。
 *
 * 侧边目录树在选中文件后才首次挂载，其初次加载会广播当前前缀；
 * 若浏览器把同前缀广播当作导航，就会立刻清空刚打开的查看器。
 */

const fileEntry = {
  path: 'probe.txt',
  type: 'file' as const,
  size_bytes: 84,
  blob_hash: 'f2b99aa5250752f34aa5b5efd3892fb4be7c2cc3fd1c0b963769f1c26bcd9e26',
  mime_type: 'text/plain',
  created_at: '2026-11-20T22:03:03.838418+00:00',
}

const stubs = {
  VBtn: { template: '<button><slot /></button>' },
  VIcon: { template: '<i />' },
  VSelect: { template: '<select />' },
  VTextField: { template: '<input />' },
  VProgressLinear: { template: '<div />' },
  DatasetCardMarkdown: { template: '<div />' },
}

/** 构造可复用的挂载选项，把侧边目录树替换成可手动广播前缀的桩。 */
function buildGlobals(treeStub: Record<string, unknown>) {
  return {
    stubs: {
      ...stubs,
      DatasetFileTree: treeStub,
      DatasetFileViewer: {
        props: ['filePath'],
        template: '<div class="viewer">{{ filePath }}</div>',
      },
    },
    provide: { httpClient: { get: vi.fn().mockResolvedValue({}) }, t: (key: string) => key },
  }
}

describe('Dataset repo files browser selection', () => {
  it('keeps the opened file when the side tree rebroadcasts the same prefix', async () => {
    let emitPrefix: (() => void) | null = null
    const treeStub = {
      props: ['initialPrefix', 'initialPath'],
      emits: ['prefix-change', 'select-file', 'files-change', 'load-error'],
      mounted(this: { $emit: (event: string, payload: string) => void }) {
        emitPrefix = () => this.$emit('prefix-change', '')
      },
      template: '<div class="tree" />',
    }

    const wrapper = mount(DatasetRepoFilesBrowser, {
      props: {
        projectId: 'p',
        datasetId: 'd',
        activeVersionId: 'v1',
        activeVersion: { id: 'v1', version: 'v1' },
        versionOptions: [],
        files: [fileEntry],
      },
      global: buildGlobals(treeStub),
    })
    await flushPromises()

    const row = wrapper.find('.repo-files__row--item')
    expect(row.exists()).toBe(true)
    await row.trigger('click')
    await flushPromises()
    expect(wrapper.find('.viewer').text()).toBe('probe.txt')

    // 目录树挂载后的同前缀广播不是导航动作，必须保留已选文件。
    expect(emitPrefix).not.toBeNull()
    emitPrefix!()
    await flushPromises()
    expect(wrapper.find('.viewer').text()).toBe('probe.txt')

    wrapper.unmount()
  })

  it('clears the opened file when the side tree navigates to another directory', async () => {
    let navigate: ((prefix: string) => void) | null = null
    const treeStub = {
      props: ['initialPrefix', 'initialPath'],
      emits: ['prefix-change', 'select-file', 'files-change', 'load-error'],
      mounted(this: { $emit: (event: string, payload: string) => void }) {
        navigate = (prefix: string) => this.$emit('prefix-change', prefix)
      },
      template: '<div class="tree" />',
    }

    const wrapper = mount(DatasetRepoFilesBrowser, {
      props: {
        projectId: 'p',
        datasetId: 'd',
        activeVersionId: 'v1',
        activeVersion: { id: 'v1', version: 'v1' },
        versionOptions: [],
        files: [fileEntry],
      },
      global: buildGlobals(treeStub),
    })
    await flushPromises()

    await wrapper.find('.repo-files__row--item').trigger('click')
    await flushPromises()
    expect(wrapper.find('.viewer').exists()).toBe(true)

    expect(navigate).not.toBeNull()
    navigate!('other/')
    await flushPromises()
    expect(wrapper.find('.viewer').exists()).toBe(false)

    wrapper.unmount()
  })
})
