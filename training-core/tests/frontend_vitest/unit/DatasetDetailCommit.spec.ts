import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import DatasetDetail from '../../../frontend/DatasetDetail.vue'

describe('Dataset detail version commit',()=>{
  it('closes the upload window and reloads the real detail after commit',async()=>{
    const router=createRouter({history:createMemoryHistory(),routes:[{path:'/datasets/:datasetId',component:DatasetDetail},{path:'/plugins/training-core/projects',component:{template:'<div />'}}]})
    await router.push('/datasets/d?projectId=p')
    const get=vi.fn(async(url:string)=>url.endsWith('/datasets/d')?{id:'d',project_id:'p',name:'Images',archived:false}:{list:[],maxPage:0,currentPage:1})
    const wrapper=mount(DatasetDetail,{global:{plugins:[router],provide:{httpClient:{get},pluginFrontendHost:{hasPermission:()=>true}},stubs:{
      VContainer:{template:'<main><slot /></main>'},VBtn:{template:'<button><slot /></button>'},VCard:{template:'<section><slot /></section>'},VIcon:true,VSpacer:true,VAlert:true,VProgressCircular:true,VSkeletonLoader:true,VAvatar:{template:'<div><slot /></div>'},VTooltip:{template:'<div class="v-tooltip-stub"><slot name="activator" :props="{}" /><slot /></div>'},
      VTabs:{template:'<nav><slot /></nav>'},VTab:{template:'<span><slot /></span>'},VMenu:true,VList:true,VListItem:true,
      VWindow:{template:'<div><slot /></div>'},VWindowItem:{template:'<div><slot /></div>'},
      VRow:{template:'<div><slot /></div>'},VCol:{template:'<div><slot /></div>'},VSelect:true,
      DatasetBranchSelector:true,DatasetVersionHistory:true,DatasetVersions:true,DatasetTagManager:true,DatasetMergeDialog:true,
      DatasetUploadDialog:{props:['modelValue'],emits:['committed'],template:'<div v-if="modelValue" role="dialog"><button @click="$emit(\'committed\', {id: \'version\'})">Commit version</button></div>'},
    }}})
    await flushPromises()
    const upload=wrapper.findAll('button').find(button=>button.text()==='上传数据')
    expect(upload).toBeDefined()
    await upload!.trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
    await wrapper.find('[role="dialog"] button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(get.mock.calls.filter(([url])=>url.endsWith('/datasets/d'))).toHaveLength(2)
    await wrapper.get('.dataset-detail__breadcrumb button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/plugins/training-core/projects')
    wrapper.unmount()
  })
})
