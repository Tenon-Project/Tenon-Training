import { mount, flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetFileTree from '@plugin/components/DatasetFileTree.vue'
import { parseDatasetFiles } from '@plugin/utils/datasetFileList'
import DatasetFileViewer from '@plugin/components/DatasetFileViewer.vue'

const stubs={
  VBtn:{template:'<button><slot /></button>'}, VIcon:{template:'<i />'},
  VAlert:{template:'<aside class="error"><slot /><slot name="append" /></aside>'},
  VList:{template:'<ul><slot /></ul>'}, VListItem:{template:'<li />'},
}

describe('Dataset file tree states',()=>{
  it('shows a real request failure instead of an empty directory, then recovers',async()=>{
    const get=vi.fn().mockRejectedValue(new Error('offline'))
    const wrapper=mount(DatasetFileTree,{props:{projectId:'p',datasetId:'d',versionId:'v'},global:{stubs,provide:{httpClient:{get}}}})
    await flushPromises()
    expect(wrapper.find('.error').text()).toContain('training_core.datasetFileTree.errors.loadFailed')
    expect(wrapper.text()).not.toContain('暂无文件')
    expect(wrapper.emitted('load-error')?.at(-1)?.[0]).toBe('training_core.datasetFileTree.errors.loadFailed')
    get.mockResolvedValue({list:[],prefix:'',recursive:true})
    await wrapper.find('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.error').exists()).toBe(false)
    expect(wrapper.emitted('load-error')?.at(-1)?.[0]).toBe('')
    wrapper.unmount()
  })
  it('rejects a malformed index rather than interpreting it as no files',()=>{
    expect(()=>parseDatasetFiles({})).toThrow()
    expect(()=>parseDatasetFiles({list:[{path:'x',type:['file'],size_bytes:0,blob_hash:'',mime_type:'',is_symlink:false,link_target:''}]})).toThrow()
    expect(parseDatasetFiles({list:[]})).toEqual([])
  })
  it('loads one directory page at a time and reuses version totals', async () => {
    const entry = { path: 'images', type: 'dir', size_bytes: 0, blob_hash: '', mime_type: '', is_symlink: false, link_target: '' }
    const get = vi.fn().mockResolvedValueOnce({ list: [entry], total: 1, files: 12005, bytes: 24010 })
      .mockResolvedValueOnce({ list: [{ ...entry, path: 'images/a', type: 'file' }], total: 12005 })
      .mockResolvedValueOnce({ list: [{ ...entry, path: 'images/b', type: 'file' }], total: 12005 })
    const wrapper = mount(DatasetFileTree, { props: { projectId: 'p', datasetId: 'd', versionId: 'v' }, global: { stubs, provide: { httpClient: { get } } } })
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(get.mock.calls[0][1].params).toMatchObject({ prefix: '', summary: true, recursive: false })
    await wrapper.get('li').trigger('click')
    await flushPromises()
    await wrapper.findAll('li').at(-1)!.trigger('click')
    await flushPromises()
    expect(get.mock.calls[2][1].params).toMatchObject({ prefix: 'images/', summary: false, recursive: false, page: 2 })
    expect(wrapper.emitted('files-change')?.at(-1)?.[0]).toHaveLength(2)
    wrapper.unmount()
  })
  it('keeps loaded rows after a retryable page failure and deduplicates the retried page', async () => {
    const row = (path: string, type: string = 'file') => ({ path, type, size_bytes: 1, mime_type: '', blob_hash: '', is_symlink: false, link_target: '' })
    const get = vi.fn().mockResolvedValueOnce({ list: [row('images', 'dir')], total: 1, files: 12005, bytes: 12005 })
      .mockResolvedValueOnce({ list: [row('images/a.png')], total: 12005 })
      .mockRejectedValueOnce(new Error('temporary'))
      .mockResolvedValueOnce({ list: [row('images/a.png'), row('images/b.png')], total: 12005 })
    const wrapper = mount(DatasetFileTree, { props: { projectId: 'p', datasetId: 'd', versionId: 'v' }, global: { stubs, provide: { httpClient: { get } } } })
    await flushPromises()
    await wrapper.get('li').trigger('click')
    await flushPromises()
    await wrapper.findAll('li').at(-1)!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.error').exists()).toBe(true)
    expect(wrapper.emitted('files-change')?.at(-1)?.[0]).toEqual([row('images/a.png')])
    await wrapper.find('.error button').trigger('click')
    await flushPromises()
    expect(get.mock.calls[3][1].params).toMatchObject({ prefix: 'images/', page: 2, summary: false })
    expect(wrapper.emitted('files-change')?.at(-1)?.[0]).toEqual([row('images/a.png'), row('images/b.png')])
    wrapper.unmount()
  })
  it('does not apply an obsolete directory response while debouncing a new search', async () => {
    vi.useFakeTimers()
    const row = (path: string) => ({ path, type: 'file', size_bytes: 1, mime_type: '', blob_hash: '', is_symlink: false, link_target: '' })
    let resolveOld!: (value: unknown) => void
    const get = vi.fn().mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve }))
      .mockResolvedValueOnce({ list: [row('new.png')], total: 1 })
    const wrapper = mount(DatasetFileTree, { props: { projectId: 'p', datasetId: 'd', versionId: 'v' }, global: { stubs, provide: { httpClient: { get } } } })
    try {
      await wrapper.setProps({ search: 'new' })
      resolveOld({ list: [row('old.png')], total: 1, files: 12005, bytes: 12005 })
      await Promise.resolve()
      expect(wrapper.emitted('files-change')?.at(-1)?.[0]).not.toEqual([row('old.png')])
      await vi.advanceTimersByTimeAsync(300)
      await Promise.resolve()
      expect(wrapper.emitted('files-change')?.at(-1)?.[0]).toEqual([row('new.png')])
      expect(get.mock.calls[1][1].params).toMatchObject({ search: 'new', summary: false })
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('ignores the old version index after switching versions',async()=>{
    const pending: Array<(value: unknown) => void> = []
    const get=vi.fn().mockImplementationOnce(()=>new Promise(resolve=>pending.push(resolve)))
      .mockResolvedValue({list:[]})
    const wrapper=mount(DatasetFileTree,{props:{projectId:'p',datasetId:'d',versionId:'old'},global:{stubs,provide:{httpClient:{get}}}})
    await wrapper.setProps({versionId:'new'})
    await flushPromises()
    const old={list:[{path:'old.txt',type:'file',size_bytes:0,blob_hash:'',mime_type:'text/plain',is_symlink:false,link_target:''}]}
    pending.forEach(resolve=>resolve(old))
    await flushPromises()
    expect(wrapper.emitted('files-change')?.at(-1)?.[0]).toEqual([])
    expect(wrapper.find('.error').exists()).toBe(false)
    wrapper.unmount()
  })
  it('keeps unavailable file content inaccessible while preserving its path',async()=>{
    const get=vi.fn().mockResolvedValue({mode:'unavailable',path:'labels.txt',size_bytes:0,mime_type:'text/plain',reason:'file_too_large_or_unindexed'})
    const wrapper=mount(DatasetFileViewer,{props:{projectId:'p',datasetId:'d',versionId:'v',filePath:'labels.txt'},global:{stubs:{...stubs,VSpacer:true},provide:{httpClient:{get}}}})
    await flushPromises()
    expect(wrapper.text()).toContain('无法在线预览')
    expect(wrapper.vm.canAccessFile).toBe(false)
    expect(wrapper.text()).toContain('labels.txt')
    wrapper.unmount()
  })
})
