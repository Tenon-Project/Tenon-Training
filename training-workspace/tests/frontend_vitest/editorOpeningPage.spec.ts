import { afterEach, describe, expect, it, vi } from 'vitest'
import { waitForEditorNavigation } from '../../frontend/composables/editorOpeningPage.ts'

function popup() {
  return { closed:false, location:{href:'about:blank'} } as unknown as Window
}
afterEach(()=>vi.useRealTimers())
describe('reserved editor navigation',()=>{
  it('detects a committed same-origin navigation',async()=>{
    vi.useFakeTimers()
    const tab=popup(), controller=new AbortController()
    const result=waitForEditorNavigation(tab,controller.signal,300)
    tab.location.href='https://panel.example/workspace/code-server/'
    await vi.advanceTimersByTimeAsync(100)
    expect(await result).toBe('navigated')
  })
  it('does not declare a silent popup to be successful',async()=>{
    vi.useFakeTimers()
    const result=waitForEditorNavigation(popup(),new AbortController().signal,300)
    await vi.advanceTimersByTimeAsync(400)
    expect(await result).toBe('blocked')
  })
  it('recognizes a deliberately closed reservation and an aborted operation',async()=>{
    const tab=popup(), controller=new AbortController()
    Object.defineProperty(tab,'closed',{value:true})
    expect(await waitForEditorNavigation(tab,controller.signal,300)).toBe('closed')
    const pending=waitForEditorNavigation(popup(),controller.signal,300)
    controller.abort()
    expect(await pending).toBe('cancelled')
  })
  it('does not attempt to read a cross-origin committed document',async()=>{
    const tab=popup()
    Object.defineProperty(tab,'location',{get(){throw new DOMException('blocked by same origin','SecurityError')}})
    expect(await waitForEditorNavigation(tab,new AbortController().signal,300)).toBe('navigated')
  })
})
