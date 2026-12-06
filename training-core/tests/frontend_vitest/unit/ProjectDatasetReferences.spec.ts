import { describe, expect, it, vi } from 'vitest'
import { loadProjectDatasetReferences } from '../../../frontend/composables/loadProjectDatasetReferences'
import type { useTrainingApi } from '../../../frontend/composables/useTrainingApi'

function api(get:ReturnType<typeof vi.fn>):ReturnType<typeof useTrainingApi>['apiCall'] {
  return async fn=>fn({get,post:vi.fn(),put:vi.fn(),delete:vi.fn()})
}
function dataset(index:number) { return {id:`d${index}`,project_id:'p',name:`Dataset ${index}`} }
describe('Project dataset references',()=>{
  it('loads late datasets and late versions before exposing reference options',async()=>{
    const get=vi.fn(async(url:string)=>{
      const uri=new URL(url,'http://localhost')
      const page=Number(uri.searchParams.get('page'))
      if(uri.pathname.endsWith('/datasets')) return {list:page===1?Array.from({length:200},(_,i)=>dataset(i)):[dataset(200)],maxPage:2,currentPage:page}
      const id=uri.pathname.split('/').at(-2)!
      if(id==='d200') return {list:Array.from({length:page===1?200:25},(_,i)=>({id:`v${(page-1)*200+i}`,version:`v${(page-1)*200+i}`,dataset_id:id,project_id:'p'})),maxPage:2,currentPage:page}
      return {list:[],maxPage:0,currentPage:1}
    })
    const groups=await loadProjectDatasetReferences(api(get),'p')
    expect(groups).toHaveLength(201)
    expect(groups.at(-1)?.versions.at(-1)?.id).toBe('v224')
    expect(groups[0].dataset.id).toBe('d0')
  })
  it('limits simultaneous dataset version requests to three',async()=>{
    let running=0,peak=0
    const get=vi.fn(async(url:string)=>{
      if(new URL(url,'http://localhost').pathname.endsWith('/datasets')) return {list:Array.from({length:9},(_,i)=>dataset(i)),maxPage:1,currentPage:1}
      running++;peak=Math.max(peak,running)
      await new Promise(resolve=>setTimeout(resolve,1))
      running--
      return {list:[],maxPage:0,currentPage:1}
    })
    expect(await loadProjectDatasetReferences(api(get),'p')).toHaveLength(9)
    expect(peak).toBe(3)
  })
  it('rejects an incomplete project catalog and stops further work',async()=>{
    let current=true
    const get=vi.fn(async(url:string)=>{
      if(new URL(url,'http://localhost').pathname.endsWith('/datasets')) return {list:[dataset(0)],maxPage:1,currentPage:1}
      current=false
      return {list:[],maxPage:0,currentPage:1}
    })
    await expect(loadProjectDatasetReferences(api(get),'p',()=>current)).rejects.toThrow()
  })
})
