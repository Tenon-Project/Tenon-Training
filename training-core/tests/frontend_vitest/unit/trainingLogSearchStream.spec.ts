import { describe, expect, it, vi } from 'vitest'
import { readLogSearchStream, searchTrainingLogs } from '@plugin/composables/trainingLogSearchStream.ts'
import type { TrainingHttpClient } from '@plugin/composables/useTrainingApi.ts'

const job = 'f0050000-0000-4000-8000-000000000001'
const exec = 'f0050000-0000-4000-8000-000000000002'
const search = 'a'.repeat(32)
const epoch = '9', asOf = '2026-12-31T00:00:00Z'
const resume = { status: 1, data: { async_required: true, resume_token: 'signed-resume', items: [], backend_epoch: epoch, as_of: asOf, coverage: 'partial', history_status: 'full', next_cursor: null } }
const created = { status: 1, data: { search_id: search, state: 'queued', backend_epoch: epoch, as_of: asOf } }
const rawHit = { execution_id: exec, stream: 'stderr', seq_start: '1', seq_end: '2', line_start: '0', refresh_index: 0, segment_start: '0', text: '中文😀', match_start: '0', match_end: '6', display_ranges: [[0,2]] }
const progress = (items: unknown[], scanned: string, matched: string) => ({ search_id: search, state: 'running', scanned_bytes: scanned, matched, total_bytes: null, items })
const done = { search_id: search, state: 'completed', scanned_bytes: '10', total_bytes: '10', matched: '1', items: [], coverage: 'complete', history_status: 'full', next_cursor: null }
const encode = (id: number,event: string,data: unknown) => `id: ${id}\r\nevent: ${event}\r\ndata: ${JSON.stringify(data)}\r\n\r\n`
function splitStream(text: string, piece = 3) {
  const bytes = new TextEncoder().encode(text)
  return new ReadableStream<Uint8Array>({ start(controller) {
    for (let offset=0;offset<bytes.length;offset+=piece) controller.enqueue(bytes.slice(offset,offset+piece))
    controller.close()
  } })
}
describe('authorized incremental training log search',()=>{
  it('decodes split UTF-8 and CRLF frames without fake progress',async()=>{
    const frames: unknown[]=[]
    const result=await readLogSearchStream(splitStream(encode(1,'matches',progress([rawHit],'8','1'))+encode(2,'done',done)),new AbortController().signal,(id,event,data)=>{
      frames.push([id,event,data])
      return event==='done'
    })
    expect(result).toBe(true)
    expect(frames).toEqual([[1,'matches',progress([rawHit],'8','1')],[2,'done',done]])
  })
  it('uses signed resume, host stream adapter, Last-Event-ID and server byte offsets',async()=>{
    let attempt=0
    const get=vi.fn(async (url: string)=> {
      if(!url.endsWith('/events'))return resume
      attempt++
      return attempt===1?splitStream(encode(1,'matches',progress([rawHit],'8','1'))):splitStream(encode(2,'done',done))
    })
    const post=vi.fn(async (_url:string,_body:unknown,_config?:unknown)=>created),del=vi.fn(async()=>({}))
    const onUpdate=vi.fn()
    const http={get,post,delete:del} as unknown as TrainingHttpClient
    const result=await searchTrainingLogs({http,jobId:job,executionId:exec,query:{keyword:'中文',stream:'stderr',limit:100,direction:'newer'},signal:new AbortController().signal,onUpdate})
    expect(post.mock.calls[0]?.[1]).toEqual({execution_id:exec,stream:'stderr',keyword:'中文',direction:'newer',limit:100,resume_token:'signed-resume'})
    const calls=get.mock.calls.filter(([url])=>url.endsWith('/events')) as unknown as [string,{adapter:string,responseType:string,headers:Record<string,string>}][]
    expect(calls[0]?.[0]).toContain('/logs/searches/'+search+'/events')
    expect(calls.map(([,config])=>[config.adapter,config.responseType,config.headers['Last-Event-ID']])).toEqual([['fetch','stream','0'],['fetch','stream','1']])
    expect(onUpdate.mock.calls.map(([event])=>[event.state,event.scannedBytes,event.matched])).toEqual([['running','8','1'],['completed','10','1']])
    expect(result.items.map(item=>[item.text,item.match?.start,item.match?.end])).toEqual([['中文😀','0','6']])
    expect(del).not.toHaveBeenCalled()
  })
  it('cancels the reader and its owned server search when the component aborts',async()=>{
    const controller=new AbortController()
    let connected!:()=>void
    const entered=new Promise<void>(resolve=>{connected=resolve})
    const cancel=vi.fn()
    const get=vi.fn(async (url:string)=>{
      if(!url.endsWith('/events'))return resume
      connected()
      return new ReadableStream<Uint8Array>({cancel})
    })
    const del=vi.fn(async()=>({}))
    const http={get,post:vi.fn(async()=>created),delete:del} as unknown as TrainingHttpClient
    const result=searchTrainingLogs({http,jobId:job,query:{keyword:'中文',limit:100,direction:'newer'},signal:controller.signal,onUpdate:vi.fn()})
    await entered
    await Promise.resolve()
    controller.abort()
    await expect(result).rejects.toMatchObject({name:'AbortError'})
    expect(del).toHaveBeenCalledWith(expect.stringContaining('/logs/searches/'+search),expect.any(Object))
    expect(cancel).toHaveBeenCalled()
  })
})
