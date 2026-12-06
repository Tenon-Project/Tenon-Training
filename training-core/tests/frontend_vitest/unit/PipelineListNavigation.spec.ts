import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import { pipelineSelection, usePipelineListNavigation } from '../../../frontend/composables/usePipelineListNavigation.ts'
import type { PipelineListItem } from '../../../frontend/types/pipeline.ts'

const id = '34f1063b-3e09-4d8c-a150-397a7b9ddd02'
const project = '66c00f28-53c0-4988-80e7-5b362f73feb7'
const item: PipelineListItem = {
  pipeline_id: id, project_id: project, name: 'pipeline', description: '', version: 1,
  is_valid: true, validation_error: null, ready_to_run: false, step_count: 1, trigger_mode: 'manual',
  latest_run_state: null, latest_run_at: null, owner_name: '', created_at: '', updated_at: '',
}
async function render(query = '', ready = true) {
  const items = ref([item]); const loaded = ref(ready)
  const select = vi.fn(); const clear = vi.fn(); const invalid = vi.fn()
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/pipelines', component: defineComponent({ render: () => h('div') }) }] })
  await router.push(`/pipelines${query}`)
  await router.isReady()
  let navigation!: ReturnType<typeof usePipelineListNavigation>
  const wrapper = mount(defineComponent({ setup() {
    navigation = usePipelineListNavigation({ items, projectId: ref(project), ready: loaded, select, clear, invalid })
    return () => h('div')
  } }), { global: { plugins: [router] } })
  await flushPromises()
  return { router, wrapper, navigation, loaded, items, select, clear, invalid }
}
describe('流水线详情路由恢复', () => {
  it('只接受当前项目列表内的单个 UUID，拒绝重复、未知和跨项目参数', () => {
    expect(pipelineSelection({ pipelineId: id }, [item], project)).toEqual(item)
    expect(pipelineSelection({ pipelineId: [id, id] }, [item], project)).toBeNull()
    expect(pipelineSelection({ pipelineId: '../private' }, [item], project)).toBeNull()
    expect(pipelineSelection({ pipelineId: id }, [item], 'other')).toBeNull()
    expect(pipelineSelection({ pipelineId: id }, [], project)).toBeNull()
  })
  it('初始深链等待列表加载完成再恢复，避免误报无权限或缺失资源', async () => {
    const state = await render(`?pipelineId=${id}`, false)
    expect(state.select).not.toHaveBeenCalled()
    expect(state.invalid).not.toHaveBeenCalled()
    state.loaded.value = true; await flushPromises()
    expect(state.select).toHaveBeenCalledWith(item)
    state.wrapper.unmount()
  })
  it('打开/关闭保留其他 query，前进后退恢复详情', async () => {
    const state = await render('?tab=all')
    await state.navigation.open(item); await flushPromises()
    expect(state.router.currentRoute.value.query).toEqual({ tab: 'all', pipelineId: id })
    expect(state.select).toHaveBeenCalledTimes(1)
    await state.navigation.close(); await flushPromises()
    expect(state.router.currentRoute.value.query).toEqual({ tab: 'all' })
    state.router.back(); await flushPromises()
    expect(state.select).toHaveBeenCalledTimes(2)
    state.router.forward(); await flushPromises()
    expect(state.router.currentRoute.value.query).toEqual({ tab: 'all' })
    state.wrapper.unmount()
  })
  it('无效深链只清除详情和提示错误，不发起资源选择', async () => {
    const state = await render(`?pipelineId=${id}&pipelineId=${id}`)
    expect(state.select).not.toHaveBeenCalled()
    expect(state.clear).toHaveBeenCalled()
    expect(state.invalid).toHaveBeenCalledTimes(1)
    await state.navigation.open({ ...item, project_id: 'other' })
    expect(state.router.currentRoute.value.query.pipelineId).toEqual([id, id])
    state.wrapper.unmount()
  })
})
