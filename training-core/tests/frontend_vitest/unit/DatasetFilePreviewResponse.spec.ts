import { afterEach, describe, expect, it, vi } from 'vitest'
import { fetchDatasetFileBlob } from '@plugin/composables/useDatasetFilePreview'
import { mount, flushPromises } from '@vue/test-utils'
import DatasetFileViewer from '@plugin/components/DatasetFileViewer.vue'
import zhCN from '@plugin/i18n/zh-CN.json'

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
    expect(wrapper.vm.editableText).toBe(await original.text())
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
    expect(wrapper.vm.editableText).toBe('new file')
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


describe('GitHub-style dataset file viewer', () => {
  const stubs = { VBtn: { template: '<button><slot /></button>' }, VIcon: true, VSpacer: true, VAlert: true }
  async function viewFile(path: string, original: Blob, embeddedBrowser = true) {
    class FileRequest extends PreviewRequest { response = original }
    class PreviewURL extends URL {
      static createObjectURL = vi.fn(() => 'blob:dataset-preview')
      static revokeObjectURL = vi.fn()
    }
    vi.stubGlobal('XMLHttpRequest', FileRequest)
    vi.stubGlobal('URL', PreviewURL)
    const get = vi.fn().mockResolvedValue({ status: 1, data: {
      mode: 'presigned', presigned_url: 'http://localhost:9000/bucket/data', size_bytes: original.size, mime_type: original.type,
    } })
    const wrapper = mount(DatasetFileViewer, {
      props: { projectId: 'p', datasetId: 'd', versionId: 'v', filePath: path, embeddedBrowser },
      global: { provide: { httpClient: { get } }, stubs },
    })
    await flushPromises()
    return wrapper
  }

  it('renders safe code with line numbers, tokens and complete editable source without duplicate embedded header', async () => {
    const text = 'def hello():\n    return "<script>alert(1)</script>"\n# comment'
    const wrapper = await viewFile('train.py', new Blob([text], { type: 'text/plain' }))
    const lines = wrapper.findAll('.dataset-file-viewer__line')
    expect(lines.map(line => line.attributes('data-line'))).toEqual(['1', '2', '3'])
    expect(wrapper.find('pre').text()).toBe(text)
    expect(wrapper.find('.dataset-file-viewer__token--keyword').text()).toBe('def')
    expect(wrapper.find('.dataset-file-viewer__token--string').text()).toContain('<script>')
    expect(wrapper.find('script').exists()).toBe(false)
    expect(wrapper.find('.dataset-file-viewer__name').exists()).toBe(false)
    expect(wrapper.find('.dataset-file-viewer__header').exists()).toBe(false)
    expect(wrapper.vm.canCopyContent).toBe(true)
    expect(wrapper.vm.editableText).toBe(text)
    expect(wrapper.vm.canEditText).toBe(true)
    wrapper.unmount()
  })

  it('delegates embedded copying to the parent while standalone keeps its control', async () => {
    const clipboard = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText: clipboard } })
    const embedded = await viewFile('config.yaml', new Blob(['name: test'], { type: 'text/plain' }))
    expect(embedded.find('.dataset-file-viewer__header').exists()).toBe(false)
    expect(await embedded.vm.copyTextContent()).toBe(true)
    expect(clipboard).toHaveBeenCalledWith('name: test')
    clipboard.mockRejectedValue(new Error('clipboard blocked'))
    expect(await embedded.vm.copyTextContent()).toBe(false)
    embedded.unmount()
    const standalone = await viewFile('config.yaml', new Blob(['name: test'], { type: 'text/plain' }), false)
    expect(standalone.find('.dataset-file-viewer__header').exists()).toBe(true)
    expect(standalone.find('[aria-label="复制内容"]').exists()).toBe(true)
    standalone.unmount()
  })

  it('renders markdown by default and switches to the numbered source', async () => {
    const text = '# 训练说明\n\n**基础模型**'
    const wrapper = await viewFile('README.md', new Blob([text], { type: 'text/markdown' }))
    expect(wrapper.find('h1').text()).toBe('训练说明')
    const buttons = wrapper.findAll('.dataset-file-viewer__mode-btn')
    expect(buttons[0].attributes('aria-pressed')).toBe('true')
    await buttons[1].trigger('click')
    expect(buttons[1].attributes('aria-pressed')).toBe('true')
    expect(wrapper.find('pre').text()).toBe(text)
    expect(wrapper.findAll('.dataset-file-viewer__line')).toHaveLength(3)
    wrapper.unmount()
  })

  it('exposes complete strict UTF-8 source up to 1 MiB without enlarging the preview', async () => {
    const text = '\uFEFF' + 'a'.repeat(1024 * 1024 - 6) + '中'
    const exact = new Blob([text], { type: 'text/plain' })
    expect(exact.size).toBe(1024 * 1024)
    const long = await viewFile('long.txt', exact)
    expect(long.vm.canEditText).toBe(true)
    expect(long.vm.editableText).toBe(text)
    expect(long.find('pre').text().length).toBeLessThanOrEqual(256 * 1024)
    long.unmount()
    const oversized = await viewFile('oversized.txt', new Blob([text, 'x'], { type: 'text/plain' }))
    expect(oversized.vm.canEditText).toBe(false)
    expect(oversized.vm.editableText).toBe(null)
    expect(oversized.vm.canAccessFile).toBe(true)
    oversized.unmount()
  })

  it('never exposes malformed UTF-8 or binary data, including after the preview boundary', async () => {
    const badTail = await viewFile('invalid-tail.txt', new Blob(['a'.repeat(300 * 1024), new Uint8Array([0xff])], { type: 'text/plain' }))
    expect(badTail.find('pre').exists()).toBe(false)
    expect(badTail.vm.editableText).toBe(null)
    expect(badTail.vm.canAccessFile).toBe(true)
    badTail.unmount()
    const controls = await viewFile('controls.txt', new Blob(['a'.repeat(300 * 1024), '\u0000'], { type: 'text/plain' }))
    expect(controls.vm.canEditText).toBe(false)
    controls.unmount()
    const binary = await viewFile('invalid.txt', new Blob([new Uint8Array([0xff, 0xff, 0x00])], { type: 'text/plain' }))
    expect(binary.find('pre').exists()).toBe(false)
    expect(binary.vm.canEditText).toBe(false)
    expect(binary.vm.canAccessFile).toBe(true)
    binary.unmount()
  })

  it.each([['song.wav', 'audio/wav', 'audio'], ['sample.webm', 'video/webm', 'video']])('preserves native controls for %s', async (path, mime, tag) => {
    const wrapper = await viewFile(path, new Blob(['media fixture'], { type: mime }), false)
    expect(wrapper.find(tag).attributes('src')).toBe('blob:dataset-preview')
    expect(wrapper.find(tag).attributes()).toHaveProperty('controls')
    expect(wrapper.find('.dataset-file-viewer__name').text()).toBe(path)
    expect(wrapper.vm.canEditText).toBe(false)
    await wrapper.find(tag).trigger('error')
    await flushPromises()
    expect(wrapper.vm.canAccessFile).toBe(true)
    wrapper.unmount()
  })
})
