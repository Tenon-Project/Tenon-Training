import { flushPromises, mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

const io = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  confirm: vi.fn(),
  success: vi.fn(),
}))

vi.mock('@plugin/composables/useTrainingApi.ts', () => ({
  useTrainingApi: () => ({
    apiCall: (request: (client: { get: typeof io.get; post: typeof io.post }) => Promise<unknown>) => request({ get: io.get, post: io.post }),
    confirm: io.confirm,
    showSuccess: io.success,
  }),
}))

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({
    t: (key: string, fallback?: string, params?: Record<string, unknown>) => {
      if (!fallback) return key
      return params
        ? fallback.replace(/\{(\w+)\}/g, (_, name: string) => String(params[name] ?? `{${name}}`))
        : fallback
    },
  }),
}))

import ProjectMembers from '@plugin/components/ProjectMembers.vue'
import { trainingEndpoints } from '@plugin/composables/trainingEndpoints.ts'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

const vuetify = createVuetify({ components })

function makeMembers(count = 2) {
  const list = [
    {
      user_id: 1,
      username: 'ta-apiadmin',
      user: { id: 1, username: 'ta-apiadmin', display_name: 'HTTP独立验收管理员' },
      role: 'owner',
      joined_at: '2026-12-09T00:00:00Z',
    },
    {
      user_id: 2,
      username: 'ta-member',
      user: { id: 2, username: 'ta-member', display_name: '训练验收-member' },
      role: 'developer',
      joined_at: '2026-12-09T00:00:00Z',
    },
  ]
  for (let index = 3; index <= count; index += 1) {
    list.push({
      user_id: index,
      username: `user-${index}`,
      user: { id: index, username: `user-${index}`, display_name: `Member ${index}` },
      role: index % 2 === 0 ? 'viewer' : 'admin',
      joined_at: '2026-12-09T00:00:00Z',
    })
  }
  return list
}

describe('ProjectMembers UI polish and dropdown behavior', () => {
  beforeEach(() => {
    io.get.mockReset().mockResolvedValue({ list: makeMembers(2) })
    io.post.mockReset().mockResolvedValue({ changed: true })
    io.confirm.mockReset().mockResolvedValue(false)
    io.success.mockReset()
  })

  it('offers only assignable roles (admin/developer/viewer) in the role dropdown and aligns static owner badge', async () => {
    const wrapper = mount(ProjectMembers, {
      props: {
        projectId: 'project-1',
        project: { owner_user_id: 1 },
        canManage: true,
        active: true,
      },
      global: {
        plugins: [vuetify],
        stubs: {
          PluginUserAvatar: true,
        },
      },
    })
    await flushPromises()

    const desktopSelect = wrapper.get('.project-members__desktop-table').getComponent({ name: 'VSelect' })
    const items = desktopSelect.props('items') as Array<{ value: string; label: string; hint: string }>
    expect(items.map(item => item.value)).toEqual(['admin', 'developer', 'viewer'])
    expect(items.some(item => item.value === 'owner')).toBe(false)
    expect(desktopSelect.classes()).toContain('project-members__role-select--developer')

    const ownerBadge = wrapper.get('.project-members__desktop-table .project-members__role-badge')
    expect(ownerBadge.text()).toContain('所有者')
    expect(ownerBadge.classes()).toContain('project-members__role-badge--owner')
    const rows = wrapper.get('.project-members__desktop-table').findAll('tbody tr')
    expect(rows[0].get('td:last-child').text()).toBe('—')
    expect(rows[0].get('td:last-child span').attributes('title')).toContain('所有者')
    expect(rows[0].find('button').exists()).toBe(false)
    expect(rows[1].find('.project-members__remove-btn').exists()).toBe(true)

    wrapper.unmount()
  })

  it('disables the row selector while role update is in flight and completes update cleanly', async () => {
    let finishPost: (value: unknown) => void = () => undefined
    io.post.mockImplementationOnce(() => new Promise((resolve) => { finishPost = resolve }))

    const wrapper = mount(ProjectMembers, {
      props: {
        projectId: 'project-1',
        project: { owner_user_id: 1 },
        canManage: true,
        active: true,
      },
      global: {
        plugins: [vuetify],
        stubs: {
          PluginUserAvatar: true,
        },
      },
    })
    await flushPromises()

    const desktopSelect = wrapper.get('.project-members__desktop-table').getComponent({ name: 'VSelect' })
    desktopSelect.vm.$emit('update:modelValue', 'admin')
    await flushPromises()

    expect(desktopSelect.props('disabled')).toBe(true)
    expect(desktopSelect.props('loading')).toBe(true)

    finishPost({ changed: true })
    await flushPromises()
    await flushPromises()

    expect(io.post).toHaveBeenCalledWith(trainingEndpoints.projects.updateMemberRole('project-1', 2), { role: 'admin' })
    expect(io.success).toHaveBeenCalledWith('角色已更新')
    expect(wrapper.get('.project-members__desktop-table').getComponent({ name: 'VSelect' }).props('disabled')).toBe(false)
    wrapper.unmount()
  })

  it('shows an empty-filter state with clear action when search matches no members', async () => {
    io.get.mockResolvedValue({ list: makeMembers(5) })

    const wrapper = mount(ProjectMembers, {
      props: {
        projectId: 'project-1',
        project: { owner_user_id: 1 },
        canManage: true,
        active: true,
      },
      global: {
        plugins: [vuetify],
        stubs: {
          PluginUserAvatar: true,
        },
      },
    })
    await flushPromises()

    const searchInput = wrapper.get('.project-members__search input')
    await searchInput.setValue('nonexistent-member-xyz')
    await flushPromises()

    expect(wrapper.find('.project-members__empty-filter').exists()).toBe(true)
    expect(wrapper.find('.project-members__desktop-table').exists()).toBe(false)

    await wrapper.get('.project-members__empty-filter button').trigger('click')
    await flushPromises()

    expect(wrapper.find('.project-members__empty-filter').exists()).toBe(false)
    expect(wrapper.find('.project-members__desktop-table').exists()).toBe(true)
    wrapper.unmount()
  })

  it('retains the ordinary member remove action and hides all write controls without management permission', async () => {
    io.confirm.mockResolvedValue(true)
    const wrapper = mount(ProjectMembers, {
      props: { projectId: 'project-1', project: { owner_user_id: 1 }, canManage: true, active: true },
      global: { plugins: [vuetify], stubs: { PluginUserAvatar: true } },
    })
    await flushPromises()
    await wrapper.get('.project-members__desktop-table tbody tr:nth-child(2) .project-members__remove-btn').trigger('click')
    await flushPromises()
    expect(io.post).toHaveBeenCalledWith(trainingEndpoints.projects.removeMember('project-1', 2), {})
    await wrapper.setProps({ canManage: false })
    expect(wrapper.get('.project-members__desktop-table').findAllComponents({ name: 'VSelect' })).toHaveLength(0)
    expect(wrapper.findAll('.project-members__remove-btn')).toHaveLength(0)
    wrapper.unmount()
  })
})
