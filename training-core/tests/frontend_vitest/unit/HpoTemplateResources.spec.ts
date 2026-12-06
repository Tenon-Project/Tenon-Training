import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import HpoTemplateResources from '../../../frontend/components/HpoTemplateResources.vue'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb', preset = '94802e79-a693-4351-9603-b4a8975eaca1'
const environment = '6e4b9ec0-9a2d-435c-bcff-3b086f14c0e9', code = '8b2d1a97-c101-4c52-a8dd-4b1e3b6f2100'
const codeRecord = { id: code, project_id: project, repository_id: null, upload_package_id: null, source_kind: 'upload', commit_sha: '', commit_subject: '', commit_author: '', committed_at: null, content_hash: 'a'.repeat(64), object_key: 'tests/code.tgz', size_bytes: 1, branch: '', ref: '', archive_format: 'tar.gz', status: 'ready', created_at: '2026-10-14T00:00:00Z', error_message: '' }
const select = { props: ['modelValue','items','itemTitle','itemValue','label','disabled'], emits: ['update:modelValue'], template: '<select :aria-label="label" :disabled="disabled" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option value=""></option><option v-for="row in items" :value="row[itemValue]">{{ row[itemTitle] }}</option></select>' }
function harness(codeRows: unknown[] = [codeRecord], canRead = true) {
  const get = vi.fn(async (url: string) => {
    if (url.includes('code-snapshots')) return { list: codeRows }
    if (url.includes('/versions')) return { list: [{ id: environment, preset_id: preset, project_id: project, version: 1, kind: 'docker', spec_json: {} }], currentPage: 1, maxPage: 1 }
    return { list: [{ id: preset, project_id: project, name: 'PyTorch', archived: false }], currentPage: 1, maxPage: 1, project_name: '项目' }
  })
  const wrapper = mount(HpoTemplateResources, { props: { projectId: project, canReadEnvironment: canRead, canReadSnapshots: canRead, busy: false }, global: { provide: { httpClient: { get } }, stubs: { VSelect: select, VAlert: { template:'<div><slot /></div>' }, VBtn: { props:['disabled'], emits:['click'], template:'<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' } } } })
  return { wrapper, get }
}
describe('HPO受权资源选择', () => {
  it('实际目录/版本与Ready列表生成同项目引用', async () => {
    const ctx = harness(); await flushPromises()
    expect(ctx.wrapper.emitted('selection')?.at(-1)?.[0]).toEqual({ environment, snapshot: code })
    expect(ctx.wrapper.emitted('available')?.at(-1)).toEqual([true])
    expect(ctx.get.mock.calls.map(call => call[0])).toHaveLength(3)
    expect(ctx.wrapper.text()).not.toContain(code)
    ctx.wrapper.unmount()
  })
  it.each([[{ ...codeRecord, status: 'pending' }], [{ ...codeRecord, project_id: preset }], [codeRecord,codeRecord]])('未Ready、跨项目和重复快照不能作为可提交引用', async rows => {
    const ctx = harness(rows); await flushPromises()
    expect(ctx.wrapper.emitted('available')?.at(-1)).toEqual([false])
    expect(ctx.wrapper.emitted('selection')?.at(-1)?.[0]).toMatchObject({ snapshot: '' })
    ctx.wrapper.unmount()
  })
  it('无资源读取权限不发GET并禁用选择', async () => {
    const ctx = harness([],false); await flushPromises()
    expect(ctx.get).not.toHaveBeenCalled()
    expect(ctx.wrapper.emitted('available')?.at(-1)).toEqual([false])
    expect(ctx.wrapper.findAll('select').every(field => field.attributes('disabled') !== undefined)).toBe(true)
    ctx.wrapper.unmount()
  })
})
