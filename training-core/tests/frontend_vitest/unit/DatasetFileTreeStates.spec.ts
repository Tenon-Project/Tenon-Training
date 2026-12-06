import { mount, flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import DatasetFileTree from '../../../frontend/components/DatasetFileTree.vue'
import { parseDatasetFiles } from '../../../frontend/utils/datasetFileList'
import DatasetFileViewer from '../../../frontend/components/DatasetFileViewer.vue'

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
  it('ignores the old version index after switching versions',async()=>{
    const pending: Array<(value: unknown) => void> = []
    const get=vi.fn().mockImplementationOnce(()=>new Promise(resolve=>pending.push(resolve)))
      .mockImplementationOnce(()=>new Promise(resolve=>pending.push(resolve)))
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
