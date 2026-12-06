import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import CvatConnectionTable from '../../../frontend/components/CvatConnectionTable.vue'
import type { CvatConnectionSummary } from '../../../frontend/cvatConnectionTypes.ts'

const connection: CvatConnectionSummary = {
  id: '35ef7458-83b4-46e8-9cf3-576b5457789b', name: '研发数据源',
  project_id: '99b663df-c977-4f4f-b828-744dbfd2824c', created_by_user_id: 1,
  last_test_status: 'never', last_tested_at: null, last_test_version: '', last_test_template_count: 0,
  last_test_error_code: '', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z',
  base_url: 'https://cvat.example.invalid', organization_slug: '', enabled: true, token_configured: true,
}
function render(canWrite = false, canAdmin = false, enabled = true, testingConnectionId = '') {
  return mount(CvatConnectionTable, {
    props: { connections: [{ ...connection, enabled }], busy: false, canWrite, canAdmin, testingConnectionId,
      importUrl: id => `/imports/new?connectionId=${id}`, testResultFor: () => undefined,
      testFailedFor: () => false, testStatusFor: () => 'never',
      verifiedSummaryParams: () => ({ version: '', count: 0 }), },
    global: { stubs: {
      VDataTable: { props: ['items'], template: '<section><article v-for="item in items" :key="item.id"><slot name="item.name" :item="item"/><slot name="item.token_configured" :item="item"/><slot name="item.enabled" :item="item"/><slot name="item.verification" :item="item"/><slot name="item.actions" :item="item"/></article></section>' },
      VChip: { template: '<span><slot/></span>' },
      VMenu: { template: '<div><slot name="activator" :props="{}"/><slot/></div>' },
      VList: { template: '<div><slot/></div>' },
      VListItemTitle: { template: '<span><slot/></span>' },
      VListItem: { props: ['disabled', 'to'], emits: ['click'], template: '<a v-if="to" v-bind="$attrs" :href="to" :aria-disabled="disabled"><slot/></a><button v-else :disabled="disabled" @click="$emit(\'click\')"><slot/></button>' },
      VBtn: { props: ['disabled', 'loading', 'to'], emits: ['click'], template: '<a v-if="to" :href="to" :aria-disabled="disabled"><slot/></a><button v-else :disabled="disabled || loading" @click="$emit(\'click\')"><slot/></button>' },
    } },
  })
}
describe('CVAT连接表权限与动作', () => {
  it('其他连接测试在途时明确禁用测试按钮', () => {
    const wrapper = render(true, true, true, '94802e79-a693-4351-9603-b4a8975eaca1')
    expect(wrapper.findAll('button').find(item => item.text() === '测试连接')!.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('只读成员可打开详情，无写与管理入口', async () => {
    const wrapper = render()
    expect(wrapper.text()).toContain('Token 已配置')
    expect(wrapper.text()).toContain('未验证')
    for (const text of ['测试连接', '从此连接导入数据', '轮换 Token']) expect(wrapper.text()).not.toContain(text)
    expect(wrapper.find('[aria-label^="删除连接"]').exists()).toBe(false)
    await wrapper.get('.cvat-connection-name').trigger('click')
    expect(wrapper.emitted('details')?.[0]).toEqual([connection])
    wrapper.unmount()
  })
  it('写权限只开放测试与导入，不自动开放管理', async () => {
    const wrapper = render(true)
    await wrapper.findAll('button').find(item => item.text() === '测试连接')!.trigger('click')
    expect(wrapper.emitted('test')?.[0]).toEqual([connection])
    expect(wrapper.get('a').attributes('href')).toContain(connection.id)
    expect(wrapper.text()).not.toContain('轮换 Token')
    expect(wrapper.find('[aria-label^="删除连接"]').exists()).toBe(false)
    wrapper.unmount()
  })
  it('管理员保留轮换和删除事件', async () => {
    const wrapper = render(true, true)
    await wrapper.findAll('button').find(item => item.text() === '轮换 Token')!.trigger('click')
    await wrapper.get('[aria-label="删除连接 研发数据源"]').trigger('click')
    expect(wrapper.emitted('rotate')?.[0]).toEqual([connection])
    expect(wrapper.emitted('delete')?.[0]).toEqual([connection])
    wrapper.unmount()
  })
  it('停用连接禁止测试和导入，详情保持可读', async () => {
    const wrapper = render(true, true, false)
    expect(wrapper.findAll('button').find(item => item.text() === '测试连接')!.attributes('disabled')).toBeDefined()
    expect(wrapper.get('a').attributes('aria-disabled')).toBe('true')
    await wrapper.get('.cvat-connection-name').trigger('click')
    expect(wrapper.emitted('details')).toHaveLength(1)
    expect(wrapper.emitted('test')).toBeUndefined()
    wrapper.unmount()
  })
})
