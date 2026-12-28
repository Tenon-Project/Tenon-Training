import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import { ref } from 'vue'
import * as components from 'vuetify/components'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import QueueJobLiveDetails from '@plugin/components/QueueJobLiveDetails.vue'
vi.mock('@plugin/components/ResourceLineChart.vue', () => ({
  default: { props: ['series', 'title'], template: '<div class="chart-stub">{{ title }} {{ JSON.stringify(series) }}</div>' },
}))

const a = 'f0050000-0000-4000-8000-000000000001'
const b = 'f0050000-0000-4000-8000-000000000002'
const idFrom = (url: string) => url.match(/jobs\/([^/]+)/)?.[1] || ''
const envelope = (data: unknown) => ({ status: 1, data })
class Source extends EventTarget {
  static instances: Source[] = []
  close = vi.fn()
  constructor(readonly url: string) { super(); Source.instances.push(this) }
  wire(id: string, event_type: string, data: Record<string, unknown>, seq = 1) {
    const stream = this.url.includes('telemetry') ? 'telemetry' : 'all'
    this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ stream_id: 'plugin/training-core/jobs/'+id+'/'+stream, event_type, seq, data }) }))
  }
}
let errorStatus = 0
let wrongId = false
let cpu = 30
let get: ReturnType<typeof vi.fn>
let post: ReturnType<typeof vi.fn>
const wrappers: Array<ReturnType<typeof mount>> = []
const deny = (status: number) => Object.assign(new Error('denied'), { response: { status } })
beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('visualViewport', undefined)
  vi.stubGlobal('EventSource', Source)
  Object.defineProperty(document, 'hidden', { configurable: true, value: false })
  Source.instances = []
  errorStatus = 0; wrongId = false; cpu = 30
  get = vi.fn(async (url: string, _config: unknown) => {
    const id = idFrom(url)
    if (errorStatus && url.includes('/resource-series')) throw deny(errorStatus)
    if (url.includes('/logs')) return envelope({job_id: id, stream:'all', chunks: url.includes('after_seq=') ? [] : [{text: 'initial-'+id+'\n', seq: 0, offset: 0, stream:'stdout',available:true}]})
    return envelope({ job_id: wrongId ? b : id, start_ts:1000,end_ts:2000,interval:'1s',task_series:[{ts:1000,cpu_usage_percent:cpu,cpu_used_cores:cpu/100,memory_used:1024**3,memory_usage:20}],accelerator_series:[{ts:1000,accelerator_id:'gpu-1',label:'Tesla P4',gpu_util:30,memory_used:1024**3}],node_series:[],precision:{node:'none',task:'cgroup',accelerator:'allocated_device'},degraded:[],task_cpu_capacity_cores:1,task_cpu_capacity_source:'dispatch_allocation'})
  })
  post = vi.fn(async (url: string) => {
    const id = idFrom(url)
    const stream = url.includes('telemetry') ? 'telemetry' : 'all'
    return envelope({stream_id:'jobs/'+id+'/'+stream, url:'/streams/jobs/'+id+'/'+stream+'/sse',expires_at:Math.floor(Date.now()/1000)+120})
  })
})
afterEach(() => {
  wrappers.splice(0).forEach(w => w.unmount())
  vi.useRealTimers(); vi.unstubAllGlobals()
})
async function render(authorized=true, read=ref(true), admin=ref(true), jobId=a) {
  const router = createRouter({history:createMemoryHistory(),routes:[{path:'/',component:{template:'<div />'}}]})
  await router.push('/')
  const w = mount(QueueJobLiveDetails,{props:{jobId,jobState:'running',authorized},global:{
    plugins:[router,createVuetify({components})],provide:{
      httpClient:{get,post},pluginSDK:{pluginId:'training-core',i18n:(k:string)=>k},
      pluginFrontendHost:{hasPermission:(p:string)=>p==='plugin.training-core.job.read'?read.value:p==='plugin.training-core.training.scheduler.admin'?admin.value:false}
    }
  }})
  wrappers.push(w)
  await flushPromises()
  return w
}
const open = async () => { Source.instances.forEach(s=>s.dispatchEvent(new Event('open'))); await flushPromises() }
describe('queue live job detail',()=>{
  it.each([[false,true,true],[true,false,true],[true,true,false]])('does not request without all permissions (%s %s %s)',async(auth,read,admin)=>{
    const w=await render(auth,ref(read),ref(admin))
    expect(w.find('[data-test="queue-job-live-details"]').exists()).toBe(false)
    expect(get).not.toHaveBeenCalled(); expect(post).not.toHaveBeenCalled()
  })
  it('uses the real SSE clients and log history; filters wrong IDs; refreshes exact resource series and cleans up',async()=>{
    const w=await render()
    expect(Source.instances).toHaveLength(2)
    await open()
    expect(w.get('pre').text()).toContain('initial-'+a)
    expect(w.text()).toContain('Tesla P4')
    const log=Source.instances.find(s=>s.url.includes('/all/'))!
    const tele=Source.instances.find(s=>s.url.includes('/telemetry/'))!
    log.wire(b,'training.log.chunk',{job_id:b,text:'OTHER\n',offset:1,seq:1,stream:'stdout'})
    log.wire(a,'training.log.chunk',{job_id:a,text:'epoch 2\n',offset:1,seq:1,stream:'stdout'})
    cpu=42
    tele.wire(a,'training.telemetry.updated',{job_id:a,kind:'resource'})
    await vi.advanceTimersByTimeAsync(1100); await flushPromises()
    expect(w.get('pre').text()).toContain('epoch 2')
    expect(w.get('pre').text()).not.toContain('OTHER')
    expect(w.text()).toContain('"value":42')
    const calls=get.mock.calls.length
    await w.setProps({authorized:false})
    expect(w.find('[data-test="queue-job-live-details"]').exists()).toBe(false)
    expect(log.close).toHaveBeenCalled(); expect(tele.close).toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(10000)
    expect(get.mock.calls.length).toBe(calls)
  })
  it.each([401,403,404])('latches a %s resource authorization loss, hides old content, cancels both streams',async(status)=>{
    const w=await render(); await open()
    errorStatus=status
    Source.instances.find(s=>s.url.includes('telemetry'))!.wire(a,'training.telemetry.updated',{job_id:a,kind:'resource'})
    await vi.advanceTimersByTimeAsync(1100); await flushPromises()
    expect(w.find('pre').exists()).toBe(false)
    expect(w.find('[data-test="queue-job-live-details"]').exists()).toBe(false)
    expect(w.emitted('access-denied')).toHaveLength(1)
    expect(Source.instances.every(s=>s.close.mock.calls.length)).toBe(true)
    const calls=get.mock.calls.length
    await vi.advanceTimersByTimeAsync(20000)
    expect(get.mock.calls.length).toBe(calls)
  })
  it('fails closed on a mismatched resource job ID',async()=>{
    wrongId=true
    const w=await render()
    expect(w.find('[data-test="queue-job-live-details"]').exists()).toBe(false)
    expect(w.emitted('access-denied')).toHaveLength(1)
  })
  it('replaces old subscriptions and aborts old request on job switch; host permission loss cannot re-open',async()=>{
    const read=ref(true)
    const w=await render(true,read); await open()
    const old=Source.instances.slice()
    await w.setProps({jobId:b}); await flushPromises()
    expect(old.every(s=>s.close.mock.calls.length)).toBe(true)
    expect(w.get('pre').text()).toContain('initial-'+b)
    expect(w.get('pre').text()).not.toContain(a)
    expect(Source.instances.filter(s=>s.url.includes(b))).toHaveLength(2)
    read.value=false; await flushPromises()
    expect(w.find('[data-test="queue-job-live-details"]').exists()).toBe(false)
    expect(Source.instances.every(s=>s.close.mock.calls.length)).toBe(true)
    const calls=post.mock.calls.length
    read.value=true; await flushPromises(); await vi.advanceTimersByTimeAsync(15000)
    expect(post.mock.calls.length).toBe(calls)
  })
})
