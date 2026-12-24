import { defineComponent, h, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { useJobDelete } from '../../../frontend/composables/useJobDelete.ts'
const jobId='11111111-1111-1111-1111-111111111111',project='22222222-2222-2222-2222-222222222222',experiment='33333333-3333-3333-3333-333333333333'

function fixture(state='completed',permission=true,canDelete=true) {
  const job=ref({id:jobId,project_id:project,experiment_id:experiment,name:'Task',state,can_delete:canDelete})
  const allowed=ref(permission), lifecycleBusy=ref(false)
  const navigate=vi.fn(async()=>{}), confirm=vi.fn(async()=>true), notify=vi.fn(), post=vi.fn()
  const confirmPendingApproval=vi.fn(async()=> 'succeeded')
  let actions!:ReturnType<typeof useJobDelete>
  const wrapper=mount(defineComponent({setup(){actions=useJobDelete({job,canDeletePermission:allowed,lifecycleBusy,navigate});return()=>h('div')}}),{
    global:{provide:{httpClient:{post},pluginFrontendHost:{confirm,notify,confirmPendingApproval},pluginSDK:{i18n:(k:string)=>k}}},
  })
  return {wrapper,job,allowed,lifecycleBusy,navigate,confirm,notify,post,confirmPendingApproval,actions}
}

it('rejects active, unauthorized and server-ineligible tasks before confirmation',async()=>{
  for(const [state,permission,eligible] of [['running',true,true],['completed',false,true],['completed',true,false]] as const){
    const f=fixture(state,permission,eligible);await f.actions.requestDelete()
    expect(f.confirm).not.toHaveBeenCalled();expect(f.post).not.toHaveBeenCalled();f.wrapper.unmount()
  }
})

it('Guard approval is not deletion: exact same operation is checked again',async()=>{
  const f=fixture()
  f.post.mockResolvedValueOnce({job_id:jobId,deleted:false,state:'pending_approval',approval_id:'approved-id'})
        .mockResolvedValueOnce({job_id:jobId,deleted:true,state:'already_deleted',storage_cleanup_pending:true})
  await f.actions.requestDelete()
  expect(f.confirmPendingApproval).toHaveBeenCalledWith('approved-id')
  expect(f.post).toHaveBeenCalledTimes(2)
  expect(f.post.mock.calls[0][1]).toEqual({confirm:true})
  expect(f.post.mock.calls[1][1]).toEqual({confirm:true})
  expect(f.navigate).toHaveBeenCalledWith('/plugins/training-core/experiments/'+experiment)
  expect(f.notify).toHaveBeenCalledWith('任务已删除，专属数据正在后台清理','info')
  f.wrapper.unmount()
})

it('never navigates on wrong-job response or when cleanup status is missing',async()=>{
  for(const response of [
    {job_id:project,deleted:true,state:'deleted',storage_cleanup_pending:false},
    {job_id:jobId,deleted:true,state:'deleted'},
  ]){
    const f=fixture();f.post.mockResolvedValue(response);await f.actions.requestDelete()
    expect(f.navigate).not.toHaveBeenCalled();expect(f.confirmPendingApproval).not.toHaveBeenCalled();f.wrapper.unmount()
  }
})
