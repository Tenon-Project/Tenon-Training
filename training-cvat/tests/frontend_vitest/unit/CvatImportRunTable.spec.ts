import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import CvatImportRunTable from '../../../frontend/components/CvatImportRunTable.vue'

const pass = { template: '<div><slot /></div>' }
function mountTable() {
  return mount(CvatImportRunTable, { props: { items: Array.from({ length: 25 }, (_, i) => ({
    id: String(i), dataset_name: `道路-${i}`, source_kind: 'task', source_id: i + 1,
    source_name_snapshot: `标注-${i}`, template_id: 'ultralytics-yolo-detect', requested_version: 'v1', status: 'failed', progress: i,
  })), busy: false, page: 2, pageSize: 10, sortBy: [{ key: 'progress', order: 'desc' }] }, global: { stubs: {
    VDataTable: { template: '<div />' }, VCard: pass, VCardText: pass, VIcon: pass, VChip: pass,
    VProgressLinear: pass, VBtn: pass, VAlert: pass, VPagination: pass,
  } } })
}
describe('CVAT手机记录分页', () => {
  it('当前页显示按进度排序后的10条，末页5条，全部选项保留25条', async () => {
    const wrapper = mountTable()
    const names = () => wrapper.findAll('.cvat-runs__mobile-title').map(item => item.text())
    expect(names()).toEqual(Array.from({ length: 10 }, (_, i) => `道路-${14 - i}`))
    await wrapper.setProps({ page: 3 })
    expect(names()).toEqual(['道路-4', '道路-3', '道路-2', '道路-1', '道路-0'])
    await wrapper.setProps({ page: 1, pageSize: -1 })
    expect(names()).toHaveLength(25)
    wrapper.unmount()
  })
})
