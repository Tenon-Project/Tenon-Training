import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import CvatConnectionDetailPanel from '../../../frontend/components/CvatConnectionDetailPanel.vue'
import type { CvatConnectionSummary } from '../../../frontend/cvatConnectionTypes.ts'

const connection: CvatConnectionSummary = {
  id: '35ef7458-83b4-46e8-9cf3-576b5457789b', project_id: '99b663df-c977-4f4f-b828-744dbfd2824c',
  name: '研发数据源', base_url: 'https://cvat.example.invalid', organization_slug: '', enabled: true,
  token_configured: true, created_by_user_id: 1, last_test_status: 'failed',
  last_tested_at: '2026-10-09T00:00:00Z', last_test_version: '', last_test_template_count: 0,
  last_test_error_code: 'training_cvat.upstream_unavailable', created_at: '2026-10-09T00:00:00Z', updated_at: '2026-10-09T00:00:00Z',
}
function render(status: CvatConnectionSummary['last_test_status'], enabled = true) {
  return mount(CvatConnectionDetailPanel, {
    props: { connection: { ...connection, last_test_status: status, enabled }, testError: false, canWrite: false, canAdmin: false },
    global: { stubs: { VIcon: { props: ['icon', 'color'], template: '<i :data-icon="icon" :data-color="color" />' },
      VChip: { template: '<span><slot/></span>' }, VBtn: { template: '<button><slot/></button>' }, VDivider: true } },
  })
}
describe('CVAT启用状态与验证事实', () => {
  it('已启用但验证失败保留两套事实，图标不冒充成功', () => {
    const wrapper = render('failed')
    expect(wrapper.text()).toContain('已启用')
    expect(wrapper.text()).toContain('连接测试失败，请检查地址或凭据')
    expect(wrapper.text()).not.toContain('可用')
    expect(wrapper.get('.cvat-connection-detail__header i').attributes('data-icon')).toBe('mdi-alert-circle-outline')
    expect(wrapper.get('.cvat-connection-detail__header i').attributes('data-color')).toBe('error')
    wrapper.unmount()
  })
  it('未验证使用中性连接图标，只有验证成功才显示绿色勾', () => {
    const never = render('never')
    expect(never.get('.cvat-connection-detail__header i').attributes('data-color')).toBe('primary')
    expect(never.text()).toContain('尚未测试连接')
    never.unmount()
    const connected = render('connected')
    expect(connected.get('.cvat-connection-detail__header i').attributes('data-icon')).toBe('mdi-check-circle-outline')
    expect(connected.get('.cvat-connection-detail__header i').attributes('data-color')).toBe('success')
    connected.unmount()
  })
  it('停用状态不因历史验证成功变成已启用或成功图标', () => {
    const wrapper = render('connected', false)
    expect(wrapper.text()).toContain('已停用')
    expect(wrapper.text()).not.toContain('已启用')
    expect(wrapper.get('.cvat-connection-detail__header i').attributes('data-icon')).toBe('mdi-pause-circle-outline')
    wrapper.unmount()
  })
})
