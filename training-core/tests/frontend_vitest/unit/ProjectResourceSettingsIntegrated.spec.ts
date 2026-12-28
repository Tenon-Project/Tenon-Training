import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TrainingProjectPoolConfig from '@plugin/TrainingProjectPoolConfig.vue'

const projectId='aa5cf307-e163-489d-8bd4-c16f4f8d11fd'
const project={id:projectId,pool_total_gpu_hours:'100.000000',pool_used_gpu_hours:'20',pool_reserved_gpu_hours:'5',pool_remaining_gpu_hours:'75',over_committed:false,budget_source_username:'Admin',agent_auto_approve_threshold_gpu_hours:'10.000000',default_resource_pool:{slug:'p4',name:'Tesla P4'}}
const stubs={
 VAlert:{template:'<aside><slot /></aside>'},
 VBtn:{props:['disabled','loading','type'],emits:['click'],template:`<button :type="type || 'button'" :disabled="disabled || loading" @click="$emit('click')"><slot /></button>`},
 VCard:{template:'<section><slot /></section>'},VCardActions:{template:'<footer><slot /></footer>'},VCardText:{template:'<div><slot /></div>'},VCardTitle:{template:'<h3><slot /></h3>'},VDivider:{template:'<hr />'},VSpacer:{template:'<span />'},
 VDialog:{props:['modelValue'],template:'<div v-if="modelValue"><slot /></div>'},
 VSelect:{inheritAttrs:false,props:['modelValue','items','disabled'],emits:['update:modelValue'],template:`<select v-bind="$attrs" multiple :disabled="disabled" @change="$emit('update:modelValue',Array.from($event.target.selectedOptions).map(x=>x.value))"><option v-for="item in items" :value="item.slug" :selected="modelValue.includes(item.slug)">{{ item.name }}</option></select>`},
 VTextField:{inheritAttrs:false,props:['modelValue','disabled','error','errorMessages'],emits:['update:modelValue'],template:`<div><input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit('update:modelValue',$event.target.value)" /><span v-if="error">{{ errorMessages }}</span></div>`}
}
function fixture(canEditThreshold=true, canConfigureQuota=true){
 const get=vi.fn(async()=>({status:1,data:{list:[{slug:'p4',name:'Tesla P4',enabled:true,accelerator_backend:'cuda',vendor:'nvidia'},{slug:'v100',name:'Tesla V100',enabled:true,accelerator_backend:'cuda',vendor:'nvidia'}]}}))
 const post=vi.fn(async(url:string,body:Record<string,unknown>)=>{
  if(url.endsWith('/pool/preview'))return {status:1,data:{pool_used_gpu_hours:'20',pool_reserved_gpu_hours:'5',would_be_rejected:Number(body.pool_total_gpu_hours)<25,would_affect_inflight_budget_consistency:Number(body.pool_total_gpu_hours)<25,minimum_safe_pool_total_gpu_hours:'25'}}
  if(url.endsWith('/resource-settings'))return {status:1,data:{...project,pool_total_gpu_hours:String(body.pool_total_gpu_hours??project.pool_total_gpu_hours),agent_auto_approve_threshold_gpu_hours:'agent_auto_approve_threshold_gpu_hours' in body?body.agent_auto_approve_threshold_gpu_hours:project.agent_auto_approve_threshold_gpu_hours,default_resource_pool:Array.isArray(body.resource_pool_slugs)?(body.resource_pool_slugs.length?{slug:body.resource_pool_slugs[0],name:body.resource_pool_slugs[0]==='v100'?'Tesla V100':'Tesla P4'}:null):project.default_resource_pool, default_resource_pools:Array.isArray(body.resource_pool_slugs)?body.resource_pool_slugs.map(id=>({slug:id,name:id==='v100'?'Tesla V100':'Tesla P4'})):[project.default_resource_pool]}}
  throw Error('unexpected mutation')
 })
 const wrapper=mount(TrainingProjectPoolConfig,{props:{project,integrated:true,active:true,canEditThreshold,canConfigureQuota},global:{provide:{httpClient:{get,post},pluginFrontendHost:{notify:vi.fn()}},stubs}})
 return {wrapper,get,post}
}
const mutations=(post:ReturnType<typeof fixture>['post'])=>post.mock.calls.filter(([url])=>!url.endsWith('/pool/preview')).map(([url,body])=>[url,body])
describe('Unified project resource settings',()=>{
 beforeEach(()=>vi.useFakeTimers())
 afterEach(()=>vi.useRealTimers())
 it('uses one save, one confirmation, one atomic request for all three fields',async()=>{
  const {wrapper,post}=fixture();await flushPromises()
  expect(wrapper.findAll('button').filter(b=>b.text().trim()==='保存')).toHaveLength(1)
  expect(wrapper.findAll('form')).toHaveLength(1)
  await wrapper.get('select[name="resource_pool_slugs"]').setValue(['v100'])
  await wrapper.get('[data-test="project-agent-threshold"]').setValue('15')
  await wrapper.get('[data-test="training-pool-total-input"]').setValue('150')
  await vi.advanceTimersByTimeAsync(350);await flushPromises()
  await wrapper.get('form').trigger('submit');expect(mutations(post)).toHaveLength(0)
  await wrapper.get('[data-test="training-pool-confirm"]').trigger('click');await flushPromises()
  expect(mutations(post)).toEqual([[expect.stringMatching(/resource-settings$/),{resource_pool_slugs:['v100'],expected_resource_pool_slugs:['p4'],agent_auto_approve_threshold_gpu_hours:'15',expected_agent_threshold:'10.000000',pool_total_gpu_hours:'150',expected_pool_total_gpu_hours:'100.000000'}]])
  expect(wrapper.emitted('updated')).toHaveLength(1)
  expect(wrapper.get('[data-test="training-pool-save"]').attributes('disabled')).toBeDefined()
  wrapper.unmount()
 })
 it('only transmits editable changed fields and preserves threshold permission',async()=>{
  const {wrapper,post}=fixture(false);await flushPromises();expect(wrapper.find('[data-test="project-agent-threshold"]').exists()).toBe(false)
  await wrapper.get('select[name="resource_pool_slugs"]').setValue(['v100'])
  await wrapper.get('form').trigger('submit');await flushPromises()
  expect(mutations(post)).toEqual([[expect.stringMatching(/resource-settings$/),{resource_pool_slugs:['v100'],expected_resource_pool_slugs:['p4']}]])
  wrapper.unmount()
 })
 it('retains all pending changes when atomic save fails, and reset resets every field',async()=>{
  const {wrapper,post}=fixture();await flushPromises()
  await wrapper.get('select[name="resource_pool_slugs"]').setValue(['v100'])
  await wrapper.get('[data-test="project-agent-threshold"]').setValue('15')
  post.mockRejectedValueOnce(new Error('conflict'))
  await wrapper.get('form').trigger('submit');await flushPromises()
  expect(mutations(post)).toHaveLength(1);expect(wrapper.emitted('updated')).toBeUndefined()
  expect((wrapper.get('select').element as HTMLSelectElement).value).toBe('v100')
  expect((wrapper.get('[data-test="project-agent-threshold"]').element as HTMLInputElement).value).toBe('15')
  await wrapper.get('[data-test="training-pool-reset"]').trigger('click')
  expect((wrapper.get('select').element as HTMLSelectElement).value).toBe('p4')
  expect((wrapper.get('[data-test="project-agent-threshold"]').element as HTMLInputElement).value).toBe('10.000000')
  expect(wrapper.get('[data-test="training-pool-save"]').attributes('disabled')).toBeDefined()
  wrapper.unmount()
 })
 it('rejects invalid quota before submitting any field',async()=>{
  const {wrapper,post}=fixture();await flushPromises()
  await wrapper.get('select[name="resource_pool_slugs"]').setValue(['v100'])
  await wrapper.get('[data-test="training-pool-total-input"]').setValue('24')
  await vi.advanceTimersByTimeAsync(350);await flushPromises()
  await wrapper.get('form').trigger('submit');await flushPromises()
  expect(mutations(post)).toHaveLength(0)
  expect(wrapper.find('[data-test="training-pool-confirm"]').exists()).toBe(false)
  wrapper.unmount()
 })
 it('a same-project realtime refresh does not silently discard dirty inputs',async()=>{
  const {wrapper,post}=fixture();await flushPromises()
  await wrapper.get('[data-test="project-agent-threshold"]').setValue('15')
  await wrapper.setProps({project:{...project,agent_auto_approve_threshold_gpu_hours:'20',pool_reserved_gpu_hours:'6'}})
  expect((wrapper.get('[data-test="project-agent-threshold"]').element as HTMLInputElement).value).toBe('15')
  await wrapper.get('form').trigger('submit');await flushPromises()
  expect(mutations(post)[0]?.[1]).toEqual({agent_auto_approve_threshold_gpu_hours:'15',expected_agent_threshold:'10.000000'})
  wrapper.unmount()
 })
})

it('ordinary project admin can view quota and save non-quota settings only',async()=>{
  const {wrapper,post}=fixture(true,false);await flushPromises()
  expect(wrapper.find('[data-test="training-pool-total-input"]').exists()).toBe(false)
  expect(wrapper.text()).toContain('项目额度仅系统管理员可调整')
  expect(wrapper.text()).toContain('剩余额度')
  await wrapper.get('[data-test="project-agent-threshold"]').setValue('15')
  await wrapper.get('form').trigger('submit');await flushPromises()
  expect(mutations(post)).toEqual([[expect.stringMatching(/resource-settings$/),{agent_auto_approve_threshold_gpu_hours:'15',expected_agent_threshold:'10.000000'}]])
  wrapper.unmount()
})


it('selecting both pools submits one canonical array and renders both names',async()=>{
 const {wrapper,post}=fixture(true,true);await flushPromises()
 await wrapper.get('select[name="resource_pool_slugs"]').setValue(['v100','p4'])
 await wrapper.get('form').trigger('submit');await flushPromises()
 expect(mutations(post)).toEqual([[expect.stringMatching(/resource-settings$/),{resource_pool_slugs:['p4','v100'],expected_resource_pool_slugs:['p4']}]])
 expect(wrapper.emitted('updated')?.[0]?.[0]).toMatchObject({default_resource_pools:[{slug:'p4',name:'Tesla P4'},{slug:'v100',name:'Tesla V100'}]})
 wrapper.unmount()
})
