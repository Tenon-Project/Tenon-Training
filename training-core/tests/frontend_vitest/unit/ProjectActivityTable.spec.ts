import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ProjectActivityTable from '../../../frontend/components/ProjectActivityTable.vue'
import zh from '../../../frontend/i18n/zh-CN.json'

function translate(key: string): string {
  let value: unknown = zh
  for (const segment of key.split('.')) value = value && typeof value === 'object' ? (value as Record<string, unknown>)[segment] : undefined
  return typeof value === 'string' ? value : key
}

const item = { id: 'f0050000-0000-4000-8000-000000000002', name: 'LongName'.repeat(40), description: 'LongDescription'.repeat(40), state: 'failed', created_at: '2026-10-10T10:00:00Z', submitted_at: '2026-10-10T11:00:00Z', finished_at: '2026-10-10T12:00:00Z' }
afterEach(() => vi.unstubAllGlobals())
async function render(kind: 'experiments' | 'jobs', readState: 'available' | 'forbidden' | 'error' = 'available', loading = false, width = 390, empty = false, total: number | null = empty ? 0 : 1) {
  vi.stubGlobal('visualViewport', undefined); vi.stubGlobal('innerWidth', width)
  const vuetify = createVuetify({ components }); vuetify.display.width.value = width
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(ProjectActivityTable, {
    kind, readState, loading, total, page: 1, pageSize: 10, sortBy: '', descending: false, items: empty ? [] : [item], time: value => value || '—',
  }) }) }), { global: { plugins: [vuetify], provide: { pluginSDK: { i18n: translate } } } })
  await flushPromises()
  return { wrapper, table: wrapper.getComponent(ProjectActivityTable) }
}
describe('项目活动列表分层与读取状态', () => {
  it('缺失总数时不把当前页条数当成完整总数', async () => {
    const { wrapper } = await render('jobs', 'available', false, 390, false, null)
    expect(wrapper.findComponent(components.VDataTableServer).exists()).toBe(false)
    expect(wrapper.text()).toContain('暂时无法加载训练任务')
    wrapper.unmount()
  })
  it.each(['experiments', 'jobs'] as const)('手机%s详情直接可见、无多余菜单或嵌套卡片，分页保留', async kind => {
    const { wrapper, table } = await render(kind)
    expect(wrapper.find('.project-activity-table__mobile-row').exists()).toBe(true)
    expect(wrapper.find('.project-activity-table__name').text()).toBe(item.name)
    expect(wrapper.findAll('.v-card')).toHaveLength(0)
    expect(wrapper.findAll('.v-menu')).toHaveLength(0)
    expect(wrapper.find('.v-data-table-footer').exists()).toBe(true)
    await wrapper.findComponent(components.VBtn).trigger('click')
    expect(table.emitted('details')).toEqual([[item.id]])
    if (kind === 'jobs') { expect(wrapper.get('.project-activity-table__heading').text()).toContain('失败'); expect(wrapper.text()).toContain(item.submitted_at) }
    else expect(wrapper.text()).toContain(item.description)
    wrapper.unmount()
  })
  it('桌面保留原字段并固定详情末列', async () => {
    const { wrapper } = await render('experiments', 'available', false, 1280)
    expect(wrapper.find('.project-activity-table__mobile-row').exists()).toBe(false)
    expect(wrapper.find('.sm-list-table--pinned-actions').exists()).toBe(true)
    for (const label of ['名称', '描述', '创建者', '创建时间', '操作']) expect(wrapper.text()).toContain(label)
    wrapper.unmount()
  })
  it('服务失败展示重试，不能伪装空列表或保留旧操作', async () => {
    const { wrapper, table } = await render('jobs', 'error')
    expect(wrapper.text()).toContain('暂时无法加载训练任务')
    expect(wrapper.text()).not.toContain('暂无训练任务')
    expect(wrapper.findComponent(components.VDataTableServer).exists()).toBe(false)
    await wrapper.findComponent(components.VBtn).trigger('click')
    expect(table.emitted('retry')).toEqual([[]])
    wrapper.unmount()
  })
  it('权限失败没有重试或详情泄露', async () => {
    const { wrapper } = await render('experiments', 'forbidden')
    expect(wrapper.text()).toContain('暂无实验读取权限')
    expect(wrapper.findComponent(components.VBtn).exists()).toBe(false)
    expect(wrapper.text()).not.toContain(item.name)
    wrapper.unmount()
  })
  it('刷新在途显示加载而不是空状态', async () => {
    const { wrapper } = await render('jobs', 'available', true)
    expect(wrapper.findComponent(components.VSkeletonLoader).exists()).toBe(true)
    expect(wrapper.findComponent(components.VDataTableServer).exists()).toBe(false)
    expect(wrapper.text()).not.toContain('暂无训练任务')
    wrapper.unmount()
  })
  it('只有成功读取的空集合显示真实空状态', async () => {
    const { wrapper } = await render('experiments', 'available', false, 390, true)
    expect(wrapper.text()).toContain('还没有实验')
    expect(wrapper.find('.project-activity-table__empty').exists()).toBe(true)
    wrapper.unmount()
  })
})
