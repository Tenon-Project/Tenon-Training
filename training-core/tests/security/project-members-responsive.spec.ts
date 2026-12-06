import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProjectMembers from '../../frontend/components/ProjectMembers.vue'
import { trainingEndpoints } from '../../frontend/composables/trainingEndpoints.ts'

const io = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), confirm: vi.fn(), success: vi.fn() }))
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({
  useTrainingApi: () => ({
    apiCall: (request: (client: { get: typeof io.get; post: typeof io.post }) => Promise<unknown>) => request({ get: io.get, post: io.post }),
    confirm: io.confirm, showSuccess: io.success,
  }),
}))
const member = { user_id: 2, role: 'viewer', user: { display_name: 'Current member' }, joined_at: '2026-10-20T00:00:00Z' }
const pass = { template: '<div><slot /><slot name="append" /></div>' }
async function render(canManage = false) {
  const wrapper = mount(ProjectMembers, {
    props: { projectId: 'project-1', project: { owner_user_id: 1 }, canManage },
    global: { stubs: {
      VAlert: { template: '<aside role="alert"><slot /><slot name="append" /></aside>' },
      VBtn: { template: '<button><slot /></button>' }, VChip: pass, VIcon: true, VTable: pass,
      VDialog: { props: ['modelValue'], template: '<div v-if="modelValue" class="dialog"><slot /></div>' },
      VCard: pass, VCardTitle: pass, VCardText: pass, VCardActions: pass, VSpacer: true,
      VAutocomplete: { name: 'VAutocomplete', props: ['items', 'modelValue'], emits: ['update:modelValue'], template: '<div class="candidates"><span v-for="item in items" :key="item.id">{{ item.label }}</span></div>' },
      VSelect: { name: 'VSelect', props: ['modelValue', 'items'], emits: ['update:modelValue'], template: '<button />' },
      UserIdentity: { props: ['user'], template: '<span>{{ user?.display_name }}</span>' },
      PluginUserAvatar: true,
    } },
  })
  await flushPromises()
  return wrapper
}
beforeEach(() => {
  io.get.mockReset().mockResolvedValue({ list: [member] })
  io.post.mockReset().mockResolvedValue({ changed: true })
  io.confirm.mockReset().mockResolvedValue(false)
  io.success.mockReset()
})

describe('responsive project members', () => {
  it('does not publish an old role response or refresh the new project', async () => {
    let finish: (value: unknown) => void = () => undefined
    io.post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const wrapper = await render(true)
    wrapper.get('.project-members__mobile-card').getComponent({ name: 'VSelect' }).vm.$emit('update:modelValue', 'developer')
    await flushPromises()
    await wrapper.setProps({ projectId: 'project-2' })
    await flushPromises()
    finish({ changed: true })
    await flushPromises()
    expect(io.success).not.toHaveBeenCalled()
    expect(io.get).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('does not apply a stale role handler to the same user in another project', async () => {
    const wrapper = await render(true)
    const selector = wrapper.get('.project-members__mobile-card').getComponent({ name: 'VSelect' })
    const oldUpdate = selector.vm.$.vnode.props?.['onUpdate:modelValue'] as (role: string) => void
    expect(typeof oldUpdate).toBe('function')
    await wrapper.setProps({ projectId: 'project-2' })
    await flushPromises()
    oldUpdate('admin')
    await flushPromises()
    expect(io.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('keeps reader identities, roles and join dates without exposing edit controls', async () => {
    const wrapper = await render()
    const cards = wrapper.get('.project-members__mobile-list')
    expect(cards.text()).toContain('Current member')
    expect(cards.text()).toContain('查看者')
    expect(cards.get('.project-members__mobile-heading').text()).toContain('查看者')
    expect(cards.get('.project-members__mobile-card').findAll('.project-members__mobile-facts > div')).toHaveLength(1)
    expect(cards.find('[color="grey"]').exists()).toBe(false)
    expect(cards.find('button').exists()).toBe(false)
    expect(wrapper.find('.project-members__desktop-table').exists()).toBe(true)
    expect(io.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('reuses role updates but never offers owner mutation', async () => {
    io.get.mockResolvedValue({ list: [{ ...member, user_id: 1, role: 'owner' }, member] })
    const wrapper = await render(true)
    const cards = wrapper.findAll('.project-members__mobile-card')
    expect(cards[0]!.find('button').exists()).toBe(false)
    cards[1]!.findComponent({ name: 'VSelect' }).vm.$emit('update:modelValue', 'developer')
    await flushPromises()
    expect(io.post).toHaveBeenCalledWith(trainingEndpoints.projects.updateMemberRole('project-1', 2), { role: 'developer' })
    wrapper.unmount()
  })

  it('retains the removal confirmation boundary on mobile', async () => {
    const wrapper = await render(true)
    await wrapper.get('.project-members__mobile-heading button').trigger('click')
    await flushPromises()
    expect(io.confirm).toHaveBeenCalledOnce()
    expect(io.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each([403, 503])('does not turn a failed read into a successful empty list %s', async status => {
    io.get.mockRejectedValueOnce({ response: { status } })
    const wrapper = await render()
    expect(wrapper.get('[role="alert"]').text()).toContain('training_core.projectMembers.loadFailed')
    expect(wrapper.find('.project-members__empty').exists()).toBe(false)
    expect(wrapper.find('.project-members__mobile-list').exists()).toBe(false)
    expect(wrapper.get('.project-members__header').text()).not.toContain('0 人')
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.get('.project-members__mobile-list').text()).toContain('Current member')
    wrapper.unmount()
  })

  it('rejects a late response from the previous project', async () => {
    let finish: (value: unknown) => void = () => undefined
    io.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const wrapper = await render()
    await wrapper.setProps({ projectId: 'project-2' })
    await flushPromises()
    finish({ list: [{ ...member, user: { display_name: 'Private old member' } }] })
    await flushPromises()
    expect(wrapper.text()).not.toContain('Private old member')
    expect(wrapper.text()).toContain('Current member')
    wrapper.unmount()
  })

  it('does not apply a removal confirmation to a different project after navigation', async () => {
    let decide: (value: boolean) => void = () => undefined
    io.confirm.mockImplementationOnce(() => new Promise(resolve => { decide = resolve }))
    const wrapper = await render(true)
    await wrapper.get('.project-members__mobile-heading button').trigger('click')
    await wrapper.setProps({ projectId: 'project-2' })
    await flushPromises()
    decide(true)
    await flushPromises()
    expect(io.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('drops candidate results from a previous project', async () => {
    let finish: (value: unknown) => void = () => undefined
    let firstCandidates = true
    io.get.mockImplementation((url: string) => {
      if (!url.includes('/members/candidates')) return Promise.resolve({ list: [member] })
      if (firstCandidates) { firstCandidates = false; return new Promise(resolve => { finish = resolve }) }
      return Promise.resolve({ list: [{ id: 3, username: 'current-candidate' }] })
    })
    const wrapper = await render(true)
    await wrapper.get('.project-members__header button').trigger('click')
    await flushPromises()
    await wrapper.setProps({ projectId: 'project-2' })
    await flushPromises()
    await wrapper.get('.project-members__header button').trigger('click')
    await flushPromises()
    finish({ list: [{ id: 4, username: 'private-old-candidate' }] })
    await flushPromises()
    expect(wrapper.get('.candidates').text()).toContain('current-candidate')
    expect(wrapper.text()).not.toContain('private-old-candidate')
    wrapper.unmount()
  })

  it('aborts a read when its member view unmounts', async () => {
    io.get.mockImplementationOnce(() => new Promise(() => undefined))
    const wrapper = await render()
    const signal = io.get.mock.calls[0]?.[1]?.signal as AbortSignal
    wrapper.unmount()
    expect(signal.aborted).toBe(true)
  })

  it('does not continue a pending batch into the next project', async () => {
    let finish: (value: unknown) => void = () => undefined
    io.get.mockImplementation((url: string) => Promise.resolve({ list: url.includes('/members/candidates')
      ? [{ id: 3, username: 'first' }, { id: 4, username: 'second' }] : [member] }))
    io.post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const wrapper = await render(true)
    await wrapper.get('.project-members__header button').trigger('click')
    await flushPromises()
    const candidates = wrapper.getComponent({ name: 'VAutocomplete' })
    candidates.vm.$emit('update:modelValue', candidates.props('items'))
    await flushPromises()
    await wrapper.findAll('.dialog button').find(button => button.text() === '添加')!.trigger('click')
    await wrapper.setProps({ projectId: 'project-2' })
    finish({ created: true })
    await flushPromises()
    expect(io.post).toHaveBeenCalledTimes(1)
    expect(io.post.mock.calls[0]?.[0]).toBe(trainingEndpoints.projects.addMember('project-1'))
    wrapper.unmount()
  })

  it('does not resume an old batch after management permission is revoked and restored', async () => {
    let finish: (value: unknown) => void = () => undefined
    io.get.mockImplementation((url: string) => Promise.resolve({ list: url.includes('/members/candidates')
      ? [{ id: 3, username: 'first' }, { id: 4, username: 'second' }] : [member] }))
    io.post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const wrapper = await render(true)
    await wrapper.get('.project-members__header button').trigger('click')
    await flushPromises()
    const candidates = wrapper.getComponent({ name: 'VAutocomplete' })
    candidates.vm.$emit('update:modelValue', candidates.props('items'))
    await flushPromises()
    await wrapper.findAll('.dialog button').find(button => button.text() === '添加')!.trigger('click')
    await wrapper.setProps({ canManage: false })
    await wrapper.setProps({ canManage: true })
    finish({ created: true })
    await flushPromises()
    expect(io.post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
})
