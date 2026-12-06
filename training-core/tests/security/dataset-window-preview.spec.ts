import { mount, flushPromises } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import DatasetFileViewer from '../../frontend/components/DatasetFileViewer.vue'

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('Dataset window preview', () => {
  it.each(['html', 'svg'])('keeps uploaded %s active content out of the preview document', async extension => {
    const payload = extension === 'svg'
      ? '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(1)</script></svg>'
      : '<script>alert(1)</script><img src=x onerror="alert(1)">'
    const mime = extension === 'svg' ? 'image/svg+xml' : 'text/html'
    const original = new Blob([payload], { type: mime })
    class Request {
      status = 200
      response = original
      onload: (() => void) | null = null
      open = vi.fn()
      setRequestHeader = vi.fn()
      send() { this.onload?.() }
    }
    class PreviewURL extends URL {
      static createObjectURL = vi.fn().mockReturnValueOnce('blob:original').mockReturnValueOnce('blob:preview')
      static revokeObjectURL = vi.fn()
    }
    vi.stubGlobal('XMLHttpRequest', Request)
    vi.stubGlobal('URL', PreviewURL)
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    const clicked: string[] = []
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function () { clicked.push(this.href) })
    const get = vi.fn().mockResolvedValue({ status: 1, data: {
      mode: 'presigned', presigned_url: 'http://localhost:9000/bucket/file', size_bytes: original.size, mime_type: mime,
    } })
    const wrapper = mount(DatasetFileViewer, {
      props: { projectId: 'p', datasetId: 'd', versionId: 'v', filePath: 'file.' + extension },
      global: { provide: { httpClient: { get } }, stubs: { VBtn: true, VIcon: true, VSpacer: true, VAlert: true } },
    })
    await flushPromises()
    wrapper.vm.openInNewWindow()
    expect(open).toHaveBeenCalledWith('blob:preview', '_blank', 'noopener,noreferrer')
    const document = PreviewURL.createObjectURL.mock.calls.at(-1)?.[0] as Blob
    const markup = await document.text()
    expect(markup).toContain("default-src 'none'")
    expect(markup).not.toContain('<script>')
    if (extension === 'html') expect(markup).toContain('&lt;script&gt;')
    else {
      expect(markup).toContain('<img src="blob:original"')
      expect(markup).not.toContain('onload=')
    }
    wrapper.vm.doDownload()
    expect(clicked).toEqual(['blob:original'])
    expect(PreviewURL.createObjectURL.mock.calls[0][0]).toBe(original)
    wrapper.unmount()
    expect(PreviewURL.revokeObjectURL).toHaveBeenCalledWith('blob:preview')
    expect(PreviewURL.revokeObjectURL).toHaveBeenCalledWith('blob:original')
  })
})
