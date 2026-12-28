import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import WorkspaceInferenceSource from '../../frontend/components/WorkspaceAiGovernance/WorkspaceInferenceSource.vue'
import type { InferenceProvider, UserCredential } from '../../frontend/composables/inferenceGovernanceParsers.ts'

const projectId = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const repositoryId = '11111111-1111-4111-8111-111111111111'
const workspaceId = '76805f10-386a-46b1-b94e-eddf28a813b4'
const providerId = '22222222-2222-4222-8222-222222222222'
const provider: InferenceProvider = {id:providerId,name:'Managed',protocol:'openai_chat',state:'active',max_concurrency:4,base_url:'https://provider.example/v1',egress_policy:'external',timeout_seconds:30,max_request_bytes:1024,max_response_bytes:1024,max_stream_seconds:60,models_json:['test-model'],config_revision:1}
const credential: UserCredential = {id:'cred',provider_id:providerId,state:'active',version:1}
const wrapperStub = { template:'<div><slot /></div>' }

function setup(options: {allow?: boolean, credentials?: UserCredential[], get?: ReturnType<typeof vi.fn>} = {}) {
  const get = options.get ?? vi.fn(async () => ({workspace:{id:workspaceId,state:'running'}}))
  const post = vi.fn(async (_url:string, body:Record<string,unknown>) => ({...body, workspace_id:workspaceId,state:'active'}))
  const wrapper = mount(WorkspaceInferenceSource,{
    props:{projectId,repositoryId,providers:[provider],credentials:options.credentials ?? [credential]},
    global:{
      provide:{
        httpClient:{get,post},
        pluginFrontendHost:{hasPermission:()=>options.allow!==false},
        pluginSDK:{i18n:(key:string)=>key},
      },
      stubs:{
        VCard:wrapperStub,VCardTitle:wrapperStub,VCardText:wrapperStub,VAlert:wrapperStub,VRow:wrapperStub,VCol:wrapperStub,VProgressLinear:wrapperStub,
        VBtn:{props:['disabled','loading'],emits:['click'],template:'<button :disabled="disabled||loading" @click="$emit(\'click\')"><slot/></button>'},
        VSelect:{props:['items','modelValue','label','disabled'],emits:['update:modelValue'],template:`<select :aria-label="label" :value="modelValue" :disabled="disabled" @change="$emit('update:modelValue',$event.target.value)"><option value=""></option><option v-for="entry in items" :value="entry.value??entry">{{ entry.title??entry }}</option></select>`},
      },
    },
  })
  return {wrapper,get,post}
}

describe('WorkspaceInferenceSource',()=>{
  it('requires explicit source and uses a fresh exact repository-scoped workspace read before selecting personal credentials',async()=>{
    const {wrapper,get,post}=setup()
    await flushPromises()
    expect(get).toHaveBeenCalledWith(expect.stringContaining(`repository_id=${repositoryId}`),expect.anything())
    const save=wrapper.get('[data-testid="workspace-source-save"]')
    expect(save.attributes('disabled')).toBeDefined()
    await wrapper.get('select[aria-label="凭据来源"]').setValue('user')
    await save.trigger('click');await flushPromises()
    expect(get).toHaveBeenCalledTimes(2)
    expect(post).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining(`/projects/${projectId}/workspaces/${workspaceId}/inference/sessions`),
      {provider_id:providerId,model_id:'test-model',credential_source:'user',idempotency_key:expect.stringMatching(/^workspace-model-source:/)},
      expect.anything())
    expect(wrapper.emitted('saved')).toHaveLength(1)
    wrapper.unmount()
  })
  it('does not present the personal option when that provider has no active personal credential',async()=>{
    const {wrapper,post}=setup({credentials:[]});await flushPromises()
    expect(wrapper.get('select[aria-label="凭据来源"]').find('option[value="user"]').exists()).toBe(false)
    expect(post).not.toHaveBeenCalled();wrapper.unmount()
  })
  it('never saves against a different workspace that replaced the reviewed one',async()=>{
    const get=vi.fn().mockResolvedValueOnce({workspace:{id:workspaceId,state:'running'}})
      .mockResolvedValueOnce({workspace:{id:'33333333-3333-4333-8333-333333333333',state:'running'}})
    const {wrapper,post}=setup({get});await flushPromises()
    await wrapper.get('select[aria-label="凭据来源"]').setValue('user')
    await wrapper.get('[data-testid="workspace-source-save"]').trigger('click');await flushPromises()
    expect(post).not.toHaveBeenCalled();wrapper.unmount()
  })
  it('does not read or save without the workspace and inference permissions',async()=>{
    const {wrapper,get,post}=setup({allow:false});await flushPromises()
    expect(get).not.toHaveBeenCalled();expect(post).not.toHaveBeenCalled();wrapper.unmount()
  })
})
