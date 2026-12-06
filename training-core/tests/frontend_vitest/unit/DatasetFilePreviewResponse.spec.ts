import { afterEach, describe, expect, it, vi } from 'vitest'
import { fetchDatasetFileBlob } from '../../../frontend/composables/useDatasetFilePreview'
import { mount, flushPromises } from '@vue/test-utils'
import DatasetFileViewer from '../../../frontend/components/DatasetFileViewer.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

class PreviewRequest {
  status=200
  response=new Blob(['image bytes'],{type:'image/png'})
  responseType=''
  onload: (()=>void) | null=null
  onerror: (()=>void) | null=null
  open=vi.fn()
  setRequestHeader=vi.fn()
  send(): void { this.onload?.() }
}
afterEach(()=>vi.unstubAllGlobals())
describe('Dataset preview host response',()=>{
  it('bounds text preview while preserving the complete download blob', async () => {
    const original = new Blob(['a'.repeat(256 * 1024 - 1) + '中文\n' + 'b'.repeat(512 * 1024)], { type: 'text/csv' })
    class LargeRequest extends PreviewRequest { response = original }
    class PreviewURL extends URL { static createObjectURL=vi.fn(()=> 'blob:full-file'); static revokeObjectURL=vi.fn() }
    vi.stubGlobal('XMLHttpRequest', LargeRequest)
    vi.stubGlobal('URL', PreviewURL)
    const get = vi.fn().mockResolvedValue({ status: 1, data: {
      mode: 'presigned', presigned_url: 'http://localhost:9000/bucket/train.csv', size_bytes: original.size, mime_type: 'text/csv',
    } })
    const wrapper = mount(DatasetFileViewer, { props: { projectId: 'p', datasetId: 'd', versionId: 'v', filePath: 'train.csv' },
      global: { provide: { httpClient: { get } }, stubs: { VBtn: true, VIcon: true, VSpacer: true, VAlert: true } } })
    await flushPromises()
    expect(wrapper.find('pre').text().length).toBeLessThanOrEqual(256 * 1024)
    expect(wrapper.find('pre').text()).not.toContain('\uFFFD')
    expect(wrapper.text()).toContain('仅预览前 256 KiB，下载可查看完整文件')
    expect(PreviewURL.createObjectURL).toHaveBeenCalledWith(original)
    expect(wrapper.vm.canAccessFile).toBe(true)
    wrapper.unmount()
  })
  it.each([true,false])('downloads actual metadata with wrapped=%s',async wrapped=>{
    vi.stubGlobal('XMLHttpRequest',PreviewRequest)
    const meta={mode:'presigned',presigned_url:'http://localhost:9000/bucket/image.png?signature=test',size_bytes:11,mime_type:'image/png'}
    const get=vi.fn().mockResolvedValue(wrapped?{status:1,data:meta}:meta)
    const result=await fetchDatasetFileBlob({get,post:vi.fn(),put:vi.fn(),delete:vi.fn()},'project','dataset','version','train/image.png')
    expect(result?.mimeType).toBe('image/png')
    expect(await result?.blob.text()).toBe('image bytes')
    expect(get).toHaveBeenCalledWith(expect.stringContaining('/versions/version/files/train/image.png'))
  })
  it('previews text when storage serves it as generic binary content',async()=>{
    class TextRequest extends PreviewRequest { response=new Blob(['# 标注规范'],{type:'application/octet-stream'}) }
    class PreviewURL extends URL { static createObjectURL=vi.fn(()=> 'blob:preview');static revokeObjectURL=vi.fn() }
    vi.stubGlobal('XMLHttpRequest',TextRequest)
    vi.stubGlobal('URL',PreviewURL)
    const meta={mode:'presigned',presigned_url:'http://localhost:9000/bucket/README.md',size_bytes:16,mime_type:'text/markdown'}
    const get=vi.fn().mockResolvedValue({status:1,data:meta})
    const wrapper=mount(DatasetFileViewer,{props:{projectId:'p',datasetId:'d',versionId:'v',filePath:'README.md'},global:{provide:{httpClient:{get}},stubs:{VBtn:true,VIcon:true,VSpacer:true,VAlert:true}}})
    await flushPromises()
    expect(wrapper.find('pre').text()).toBe('# 标注规范')
    expect(wrapper.vm.canAccessFile).toBe(true)
    wrapper.unmount()
  })
  it('does not allocate a preview URL for an old resource response',async()=>{
    class TextRequest extends PreviewRequest { response=new Blob(['new file'],{type:'application/octet-stream'}) }
    class PreviewURL extends URL { static createObjectURL=vi.fn(()=> 'blob:new');static revokeObjectURL=vi.fn() }
    vi.stubGlobal('XMLHttpRequest',TextRequest)
    vi.stubGlobal('URL',PreviewURL)
    let resolveOld!: (value:unknown)=>void
    const meta={mode:'presigned',presigned_url:'http://localhost:9000/bucket/new.md',size_bytes:8,mime_type:'text/markdown'}
    const get=vi.fn().mockImplementationOnce(()=>new Promise(resolve=>{resolveOld=resolve})).mockResolvedValue({status:1,data:meta})
    const wrapper=mount(DatasetFileViewer,{props:{projectId:'p',datasetId:'d',versionId:'old',filePath:'old.md'},global:{provide:{httpClient:{get}},stubs:{VBtn:true,VIcon:true,VSpacer:true,VAlert:true}}})
    await wrapper.setProps({versionId:'new',filePath:'new.md'})
    await flushPromises()
    resolveOld({status:1,data:{...meta,presigned_url:'http://localhost:9000/bucket/old.md'}})
    await flushPromises()
    expect(wrapper.find('pre').text()).toBe('new file')
    expect(PreviewURL.createObjectURL).toHaveBeenCalledTimes(1)
    wrapper.unmount()
    expect(PreviewURL.revokeObjectURL).toHaveBeenCalledTimes(1)
  })
  it('retries a failed file load without changing the selected resource',async()=>{
    class TextRequest extends PreviewRequest { response=new Blob(['recovered file'],{type:'application/octet-stream'}) }
    class PreviewURL extends URL { static createObjectURL=vi.fn(()=> 'blob:recovered');static revokeObjectURL=vi.fn() }
    vi.stubGlobal('XMLHttpRequest',TextRequest)
    vi.stubGlobal('URL',PreviewURL)
    const meta={mode:'presigned',presigned_url:'http://localhost:9000/bucket/README.md',size_bytes:14,mime_type:'text/markdown'}
    const get=vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue({status:1,data:meta})
    const wrapper=mount(DatasetFileViewer,{props:{projectId:'p',datasetId:'d',versionId:'v',filePath:'README.md'},global:{provide:{httpClient:{get}},stubs:{VBtn:{template:'<button><slot /></button>'},VIcon:true,VSpacer:true,VAlert:{template:'<aside><slot /><slot name="append" /></aside>'}}}})
    await flushPromises()
    expect(wrapper.vm.canAccessFile).toBe(false)
    await wrapper.find('aside button').trigger('click')
    await flushPromises()
    expect(wrapper.find('pre').text()).toBe('recovered file')
    expect(wrapper.vm.canAccessFile).toBe(true)
    expect(get.mock.calls[0]).toEqual(get.mock.calls[1])
    wrapper.unmount()
  })
  it('does not expose object storage status diagnostics in the preview',async()=>{
    class FailingRequest extends PreviewRequest { status=500 }
    vi.stubGlobal('XMLHttpRequest',FailingRequest)
    const meta={mode:'presigned',presigned_url:'http://localhost:9000/bucket/image.png',size_bytes:11,mime_type:'image/png'}
    const get=vi.fn().mockResolvedValue({status:1,data:meta})
    const wrapper=mount(DatasetFileViewer,{props:{projectId:'p',datasetId:'d',versionId:'v',filePath:'image.png'},global:{provide:{httpClient:{get},pluginSDK:{i18n:(key:string)=>key==='training_core.datasetFileViewer.errors.loadFailed'?zhCN.training_core.datasetFileViewer.errors.loadFailed:key}},stubs:{VBtn:true,VIcon:true,VSpacer:true,VAlert:{template:'<aside><slot /></aside>'}}}})
    await flushPromises()
    expect(wrapper.find('aside').text()).toBe('加载文件失败')
    expect(wrapper.text()).not.toContain('S3 HTTP')
    expect(wrapper.vm.canAccessFile).toBe(false)
    wrapper.unmount()
  })
})
