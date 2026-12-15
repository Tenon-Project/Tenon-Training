import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import HpoTemplateResources from '../../../frontend/components/HpoTemplateResources.vue'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', preset = '94802e79-a693-4351-9603-b4a8975eaca1'
const environment = '6e4b9ec0-9a2d-435c-bcff-3b086f14c0e9'
const select = { props: ['modelValue','items','itemTitle','itemValue','label','disabled'], emits: ['update:modelValue'], template: '<select :aria-label="label" :disabled="disabled" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option value=""></option><option v-for="row in items" :value="row[itemValue]">{{ row[itemTitle] }}</option></select>' }
function harness(canRead = true) {
  const get = vi.fn(async (url: string) => {
    if (url.includes('/versions')) return { list: [{ id: environment, preset_id: preset, project_id: project, version: 1, kind: 'docker', spec_json: {} }], currentPage: 1, maxPage: 1 }
    return { list: [{ id: preset, project_id: project, name: 'PyTorch', archived: false }], currentPage: 1, maxPage: 1, project_name: '项目' }
  })
  const wrapper = mount(HpoTemplateResources, { props: { projectId: project, canReadEnvironment: canRead, busy: false }, global: { provide: { httpClient: { get } }, stubs: { VSelect: select, VAlert: { template:'<div><slot /></div>' }, VBtn: { props:['disabled'], emits:['click'], template:'<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' } } } })
  return { wrapper, get }
}
describe('HPO受权资源选择', () => {
  it('仅从项目环境目录和版本生成引用', async () => {
    const ctx = harness(); await flushPromises()
    expect(ctx.wrapper.emitted('selection')?.at(-1)?.[0]).toEqual({ environment })
    expect(ctx.wrapper.emitted('available')?.at(-1)).toEqual([true])
    expect(ctx.get.mock.calls.map(call => call[0])).toHaveLength(2)
    expect(ctx.get.mock.calls.some(([url]) => url.includes('code-snapshots'))).toBe(false)
    ctx.wrapper.unmount()
  })
  it('无资源读取权限不发GET并禁用选择', async () => {
    const ctx = harness(false); await flushPromises()
    expect(ctx.get).not.toHaveBeenCalled()
    expect(ctx.wrapper.emitted('available')?.at(-1)).toEqual([false])
    expect(ctx.wrapper.findAll('select').every(field => field.attributes('disabled') !== undefined)).toBe(true)
    ctx.wrapper.unmount()
  })
})
