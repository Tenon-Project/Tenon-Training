import {mount,flushPromises} from '@vue/test-utils'
import {afterEach,beforeEach,describe,it,expect,vi} from 'vitest'
import WorkspaceRunningLimit from '../../frontend/components/WorkspaceRunningLimit.vue'
const p='11111111-1111-4111-8111-111111111111',a='22222222-2222-4222-8222-222222222222',b='33333333-3333-4333-8333-333333333333'
const row={id:a,project_id:p,project_name:'项目 A',name:'工作区 A',state:'running',version:8,can_stop:true}
const other={...row,id:b,name:'工作区 B',state:'stopping',can_stop:false}
const token='x'.repeat(43)
const button=(wrapper:any,text:string)=>wrapper.findAll('button').find((candidate:any)=>candidate.text()===text)
function fixture() {
  let rows:any[]=[row,other]
  const get=vi.fn(async (url:string)=>url.endsWith('/stop')?{...row, stop_intent:{token,workspace_version:8}}:{items:rows,limit:2})
  const post=vi.fn(async (_url:string,_payload:unknown)=>{rows=[{...row,state:'stopping',can_stop:false},other];return {}})
  const wrapper=mount(WorkspaceRunningLimit,{global:{provide:{httpClient:{get,post},pluginFrontendHost:{hasPermission:()=>true}},stubs:{
    VBtn:{props:['disabled','loading'],emits:['click'],template:'<button :disabled="disabled||loading" @click="$emit(\'click\')"><slot/></button>'},
    VAlert:{template:'<div><slot/></div>'},VProgressLinear:true,VCheckbox:{props:['modelValue','label'],emits:['update:modelValue'],template:'<label><input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\',$event.target.checked)"/>{{label}}</label>'}
  }}})
  return {get,post,wrapper,setRows:(v:any[])=>rows=v}
}
beforeEach(()=>vi.useFakeTimers())
afterEach(()=>vi.useRealTimers())
describe('running workspace capacity recovery',()=>{
 it('lists both projects; only chosen workspace is stopped, after explicit acknowledgement; waits for confirmed release',async()=>{
   const {get,post,wrapper,setRows}=fixture();await flushPromises()
   expect(wrapper.text()).toContain('工作区 A');expect(wrapper.text()).toContain('工作区 B')
   expect(wrapper.findAll('button').filter(x=>x.text()==='结束')).toHaveLength(1)
   await button(wrapper,'结束')!.trigger('click');await flushPromises()
   expect(get.mock.calls.at(-1)![0]).toContain('/'+p+'/workspaces/'+a+'/stop')
   expect(button(wrapper,'确认结束')!.attributes('disabled')).toBeDefined()
   expect(post).not.toHaveBeenCalled()
   await wrapper.find('input').setValue(true);await button(wrapper,'确认结束')!.trigger('click');await flushPromises()
   expect(post).toHaveBeenCalledTimes(1);expect(post.mock.calls[0]![0]).toContain(a);expect(post.mock.calls[0]![1]).toMatchObject({expected_version:8,stop_intent:token,allow_unsaved:true})
   expect(button(wrapper,'继续打开编辑器')).toBeUndefined()
   setRows([other]);await vi.advanceTimersByTimeAsync(3000);await flushPromises()
   await button(wrapper,'继续打开编辑器')!.trigger('click')
   expect(wrapper.emitted('retry')).toHaveLength(1);wrapper.unmount()
 })
 it('cancel does not stop; stale target does not submit; never stops by itself',async()=>{
   const {get,post,wrapper}=fixture();await flushPromises()
   await button(wrapper,'结束')!.trigger('click');await flushPromises()
   await button(wrapper,'取消')!.trigger('click');expect(post).not.toHaveBeenCalled()
   get.mockResolvedValueOnce({...row,version:7,stop_intent:{token,workspace_version:7}} as any)
   await button(wrapper,'结束')!.trigger('click');await flushPromises()
   expect(button(wrapper,'确认结束')).toBeUndefined();expect(post).not.toHaveBeenCalled()
   wrapper.unmount()
 })
})
