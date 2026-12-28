import { flushPromises, mount } from '@vue/test-utils'
import { routerKey } from 'vue-router'
import { describe, it, expect, vi } from 'vitest'
import WorkspaceProjectReturn from '../../frontend/WorkspaceProjectReturn.vue'

const projectId = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
function setup(admin:boolean, authorized=true, project=projectId){
  const replace=vi.fn(async()=>undefined)
  const wrapper=mount(WorkspaceProjectReturn,{props:{projectId:project},global:{
    provide:{[routerKey as symbol]:{replace},pluginFrontendHost:{hasPermission:(permission:string)=>permission==='plugin.manage'?admin:authorized}},
    stubs:{VProgressLinear:true}
  }})
  return {wrapper,replace}
}
describe('WorkspaceProjectReturn',()=>{
  it('returns the administrator to the same project filtered sessions list',async()=>{
    const {wrapper,replace}=setup(true);await flushPromises()
    expect(replace).toHaveBeenCalledExactlyOnceWith({path:'/plugins/training-workspace/sessions',query:{projectId}})
    wrapper.unmount()
  })
  it('returns a regular workspace owner to the code tab without restarting or exposing admin list',async()=>{
    const {wrapper,replace}=setup(false);await flushPromises()
    expect(replace).toHaveBeenCalledExactlyOnceWith({path:`/plugins/training-core/projects/${projectId}`,query:{tab:'code'}})
    wrapper.unmount()
  })
  it('rejects invalid IDs and unavailable workspace permission',async()=>{
    for(const [authorized,project] of [[false,projectId],[true,'../malicious']] as const){
      const {wrapper,replace}=setup(false,authorized,project);await flushPromises()
      expect(replace).not.toHaveBeenCalled();wrapper.unmount()
    }
  })
})
