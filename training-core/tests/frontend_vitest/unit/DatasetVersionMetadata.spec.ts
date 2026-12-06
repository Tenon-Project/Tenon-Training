import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import DatasetVersions from '../../../frontend/components/DatasetVersions.vue'

async function renderVersions(get: ReturnType<typeof vi.fn>) {
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/',component:{template:'<div />'}}]})
  await router.push('/')
  return mount(DatasetVersions,{props:{dataset:{id:'d',name:'Images'},projectId:'p'},global:{plugins:[router],provide:{httpClient:{get}},stubs:{
    VCard:{template:'<section><slot /></section>'},VTable:{template:'<table><slot /></table>'},VChip:{template:'<span><slot /></span>'},VBtn:{template:'<button><slot /></button>'},VIcon:true,VProgressCircular:true,
    VTooltip:{template:'<span><slot name="activator" :props="{}" /><slot /></span>'},VAlert:{template:'<aside><slot /><slot name="append" /></aside>'},
  }}})
}
describe('Dataset version metadata states',()=>{
  it('shows only registered branch names rather than inventing a main branch',async()=>{
    const get=vi.fn(async(url:string)=>url.split('?')[0].endsWith('/versions')?{list:[{id:'v1',version:'v1',branch_id:''},{id:'v2',version:'v2',branch_id:'b'}],maxPage:1,currentPage:1}:{list:url.endsWith('/branches')?[{id:'b',name:'release'}]:[]})
    const wrapper=await renderVersions(get)
    await flushPromises()
    const rows=wrapper.findAll('tbody tr')
    expect(rows[0].findAll('td')[1].text()).toBe('-')
    expect(rows[1].findAll('td')[1].text()).toBe('release')
    wrapper.unmount()
  })
  it('keeps a request failure distinct from an empty version list and retries',async()=>{
    const get=vi.fn().mockRejectedValue(new Error('offline'))
    const wrapper=await renderVersions(get)
    await flushPromises()
    expect(wrapper.find('aside').text()).toContain('training_core.datasetVersions.errors.loadFailed')
    expect(wrapper.text()).not.toContain('此数据集还没有版本数据')
    get.mockResolvedValue({list:[],maxPage:0,currentPage:1})
    await wrapper.find('aside button').trigger('click')
    await flushPromises()
    expect(wrapper.find('aside').exists()).toBe(false)
    expect(wrapper.text()).toContain('此数据集还没有版本数据')
    wrapper.unmount()
  })
})
