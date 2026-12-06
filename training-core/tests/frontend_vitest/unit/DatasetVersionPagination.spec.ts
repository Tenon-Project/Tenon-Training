import { describe, expect, it, vi } from 'vitest'
import { loadDatasetVersions } from '../../../frontend/composables/loadDatasetVersions'
import type { useTrainingApi } from '../../../frontend/composables/useTrainingApi'

function row(index:number) { return {id:`version-${index}`,version:`v${index}`,project_id:'p',dataset_id:'d',total_size_bytes:0,file_count:0,sample_count:null} }
function clientCall(get:ReturnType<typeof vi.fn>):ReturnType<typeof useTrainingApi>['apiCall'] {
  return async fn=>fn({get,post:vi.fn(),put:vi.fn(),delete:vi.fn()})
}
describe('Dataset version pagination',()=>{
  it('loads the oldest version beyond the first 200 records',async()=>{
    const get=vi.fn().mockResolvedValueOnce({list:Array.from({length:200},(_,i)=>row(i)),maxPage:2,currentPage:1})
      .mockResolvedValueOnce({list:Array.from({length:25},(_,i)=>row(200+i)),maxPage:2,currentPage:2})
    const result=await loadDatasetVersions(clientCall(get),'p','d')
    expect(result).toHaveLength(225)
    expect(result.at(-1)?.version).toBe('v224')
    expect(get.mock.calls[0][0]).toContain('pageSize=200')
    expect(get.mock.calls[1][0]).toContain('page=2')
  })
  it('preserves an actual empty catalog',async()=>{
    expect(await loadDatasetVersions(clientCall(vi.fn().mockResolvedValue({list:[],maxPage:0,currentPage:1})),'p','d')).toEqual([])
  })
  it.each([
    {list:[{...row(0),project_id:'other'}],maxPage:1,currentPage:1},
    {list:[{...row(0),dataset_id:'other'}],maxPage:1,currentPage:1},
    {list:[row(0),row(0)],maxPage:1,currentPage:1},
    {list:[{...row(0),file_count:-1}],maxPage:1,currentPage:1},
    {list:[row(0)],maxPage:0,currentPage:1},
    {list:[],maxPage:51,currentPage:1},
  ])('rejects invalid or foreign catalog metadata %#',async response=>{
    await expect(loadDatasetVersions(clientCall(vi.fn().mockResolvedValue(response)),'p','d')).rejects.toThrow()
  })
  it('does not request later pages after scope cancellation',async()=>{
    let current=true
    const get=vi.fn(async()=>{current=false;return {list:Array.from({length:200},(_,i)=>row(i)),maxPage:2,currentPage:1}})
    await expect(loadDatasetVersions(clientCall(get),'p','d',()=>current)).rejects.toThrow()
    expect(get).toHaveBeenCalledTimes(1)
  })
  it('rejects a changed page count instead of silently dropping versions',async()=>{
    const get=vi.fn().mockResolvedValueOnce({list:Array.from({length:200},(_,i)=>row(i)),maxPage:2,currentPage:1}).mockResolvedValueOnce({list:[],maxPage:0,currentPage:2})
    await expect(loadDatasetVersions(clientCall(get),'p','d')).rejects.toThrow()
  })
})
