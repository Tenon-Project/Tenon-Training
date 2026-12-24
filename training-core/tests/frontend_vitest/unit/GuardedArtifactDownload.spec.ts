import { mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { expect, it, vi } from 'vitest'
import { openArtifactDownload, useGuardedArtifactDownload } from '../../../frontend/composables/useGuardedArtifactDownload.ts'

it('validates an exact server-issued path-bound ticket without any new host SDK capability', async () => {
  const id='11111111-1111-1111-1111-111111111111'
  const path=`/api/plugins/training-core/artifacts/${id}/download`
  const url=window.location.origin+path
  let resolve!: ReturnType<typeof useGuardedArtifactDownload>
  // Old host fixture provides no realtime ticket function.
  const wrapper=mount(defineComponent({setup(){resolve=useGuardedArtifactDownload();return ()=>h('div')}}))
  const response={download_mode:'guarded_stream'}
  expect(await resolve(response,path+'?download_ticket=one-time','artifacts',id)).toBe(url+'?download_ticket=one-time')
  for(const bad of ['https://other.invalid'+path+'?download_ticket=x',path,path+'?other=1',path.replace('artifacts','model-versions')+'?download_ticket=x',path+'?download_ticket=x#fragment',path+'?download_ticket=x&download_ticket=y'])
    await expect(resolve(response,bad,'artifacts',id)).rejects.toThrow()
  expect(await resolve({},'https://legacy.invalid/model?signature=1','artifacts',id)).toBe('https://legacy.invalid/model?signature=1')
  wrapper.unmount()
})

it('navigates guarded attachment using an ephemeral same-origin download anchor without a Blob or popup', ()=>{
  const click=vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(function(this:HTMLAnchorElement){expect(this.download).toBe('');expect(this.rel).toContain('noreferrer');expect(this.referrerPolicy).toBe('no-referrer')})
  const open=vi.spyOn(window,'open').mockImplementation(()=>null)
  openArtifactDownload({download_mode:'guarded_stream'},window.location.origin+'/download?download_ticket=1')
  expect(click).toHaveBeenCalledTimes(1);expect(open).not.toHaveBeenCalled()
  expect(document.querySelector('a[download]')).toBeNull()
  openArtifactDownload({},'https://legacy.invalid/model')
  expect(open).toHaveBeenCalledTimes(1)
  vi.restoreAllMocks()
})
