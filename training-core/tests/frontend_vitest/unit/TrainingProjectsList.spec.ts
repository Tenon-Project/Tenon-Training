import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingProjectsList from '../../../frontend/TrainingProjectsList.vue'
import ProjectRowActions from '../../../frontend/components/ProjectRowActions.vue'

const stubs = {
  VBtn: {
    props: ['loading', 'disabled'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VChip: { template: '<span><slot /></span>' },
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: { props: ['items'], template: '<table><tbody><tr v-for="item in items" :key="item.id"><slot name="item.status" :item="item"/><slot name="item.actions" :item="item"/></tr></tbody></table>' },
  VIcon: { template: '<i><slot /></i>' },
  VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VProgressLinear: { template: '<div />' },
  VSelect: { template: '<select><slot /></select>' },
  VTable: { template: '<table><slot /></table>' },
  VTextField: { template: '<input />' },
  TrainingProjectDeleteDialog: defineComponent({ name: 'TrainingProjectDeleteDialog', props: ['modelValue', 'projectName'], emits: ['confirm'], template: '<div />' }),
  TrainingProjectFormDialog: defineComponent({ name: 'TrainingProjectFormDialog', props: ['modelValue', 'form', 'submitting'], emits: ['update:form', 'submit'], template: '<div />' }),
  UserIdentity: defineComponent({ template: '<span />' }),
}

async function mountProjects(get: ReturnType<typeof vi.fn>, post = vi.fn(), canWrite: boolean | (() => boolean) = false,
  notify = vi.fn()) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/plugins/training-core/projects', component: TrainingProjectsList }],
  })
  await router.push('/plugins/training-core/projects')
  await router.isReady()

  return mount(TrainingProjectsList, {
    global: {
      plugins: [router],
      provide: {
        httpClient: { get, post, put: vi.fn(), delete: vi.fn() },
        pluginSDK: {
          i18n: (key: string) => ({
            'training_core.projects.errors.loadFailedTitle': '无法加载训练项目',
            'training_core.projects.errors.loadFailedText': '项目列表服务暂时不可用，请重试。',
            'training_core.common.actions.retry': '重试',
            'training_core.projects.status.available': '可用',
          }[key] ?? key),
        },
        pluginFrontendHost: {
          notify,
          hasPermission: vi.fn(() => typeof canWrite === 'function' ? canWrite() : canWrite),
        },
      },
      stubs,
    },
  })
}

describe('TrainingProjectsList', () => {
  it('没有训练任务的项目显示为可用', async () => {
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({
      status: 1,
      data: {
        currentPage: 1,
        pageSize: 200,
        maxPage: 1,
        total: 1,
        list: [{ id: 'available-project', name: '空闲项目' }],
      },
    }))
    await flushPromises()

    expect(wrapper.text()).toContain('可用')
    expect(wrapper.text()).not.toContain('已暂停')
    wrapper.unmount()
  })

  it('创建权限撤销后旧表单事件不能继续派发', async () => {
    let allowed = true
    const post = vi.fn()
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({ list: [], currentPage: 1, maxPage: 0 }), post, () => allowed)
    await flushPromises()
    const form = wrapper.findComponent({ name: 'TrainingProjectFormDialog' })
    form.vm.$emit('update:form', { name: '过期表单', pool_total_gpu_hours: '0' })
    await flushPromises(); allowed = false
    form.vm.$emit('submit'); await flushPromises()
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each(['create', 'delete'])('%s卸载后失败不弹出旧错误', async action => {
    let reject!: (error: Error) => void
    const notify = vi.fn(), post = vi.fn(() => new Promise((_yes, no) => { reject = no }))
    const get = vi.fn().mockResolvedValue({ list: [{ id: 'owned', name: '项目', can_manage_project: true }], currentPage: 1, maxPage: 1 })
    const wrapper = await mountProjects(get, post, true, notify)
    await flushPromises()
    if (action === 'create') {
      const form = wrapper.findComponent({ name: 'TrainingProjectFormDialog' })
      form.vm.$emit('update:form', { name: '旧草稿', pool_total_gpu_hours: '0' })
      await flushPromises(); form.vm.$emit('submit')
    } else {
      wrapper.findComponent(ProjectRowActions).vm.$emit('delete'); await flushPromises()
      wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' }).vm.$emit('confirm')
    }
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount(); reject(new Error('迟到错误')); await flushPromises()
    expect(notify).not.toHaveBeenCalled()
    expect(get).toHaveBeenCalledTimes(1)
  })

  it.each(['before', 'pending'])('删除权限在%s撤销后拒绝旧行权限及错误通知', async phase => {
    let allowed = true, reject!: (error: Error) => void
    const notify = vi.fn(), post = vi.fn(() => new Promise((_yes, no) => { reject = no }))
    const get = vi.fn().mockResolvedValue({ list: [{ id: 'owned', name: '项目', can_manage_project: true }], currentPage: 1, maxPage: 1 })
    const wrapper = await mountProjects(get, post, () => allowed, notify)
    await flushPromises()
    wrapper.findComponent(ProjectRowActions).vm.$emit('delete'); await flushPromises()
    if (phase === 'before') allowed = false
    wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' }).vm.$emit('confirm')
    if (phase === 'pending') {
      expect(post).toHaveBeenCalledTimes(1)
      allowed = false; reject(new Error('过期删除错误'))
    } else expect(post).not.toHaveBeenCalled()
    await flushPromises()
    expect(notify).not.toHaveBeenCalled()
    expect(get).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('失败重试复用原键，修改内容及成功后的新创建使用新键', async () => {
    const post = vi.fn().mockRejectedValueOnce(new Error('response lost'))
      .mockRejectedValueOnce(new Error('unavailable')).mockResolvedValue({ status: 1, data: { id: 'created' } })
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 0, total: 0, list: [] } }), post, true)
    await flushPromises()
    const form = wrapper.findComponent({ name: 'TrainingProjectFormDialog' })
    const payload = { name: '重试项目', slug: '', description: '', pool_total_gpu_hours: '1', agent_auto_approve_threshold_gpu_hours: '', default_image: '', group_id: '' }
    form.vm.$emit('update:form', payload)
    await flushPromises()
    form.vm.$emit('submit')
    await flushPromises()
    form.vm.$emit('submit')
    await flushPromises()
    expect(post.mock.calls[0][2]).toEqual(post.mock.calls[1][2])
    form.vm.$emit('update:form', { ...payload, name: '修改后的项目' })
    await flushPromises()
    form.vm.$emit('submit')
    await flushPromises()
    expect(post.mock.calls[2][2]).not.toEqual(post.mock.calls[1][2])
    form.vm.$emit('update:form', { ...payload, name: '修改后的项目' })
    await flushPromises()
    form.vm.$emit('submit')
    await flushPromises()
    expect(post.mock.calls[3][2]).not.toEqual(post.mock.calls[2][2])
    wrapper.unmount()
  })

  it.each(['create', 'delete'])('%s在途卸载后不再加载列表', async action => {
    let finish!: (value: unknown) => void
    const post = vi.fn(() => new Promise(resolve => { finish = resolve }))
    const get = vi.fn().mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 1, total: 1, list: [{ id: 'owned', name: '项目', can_manage_project: true }] } })
    const wrapper = await mountProjects(get, post, true)
    await flushPromises()
    if (action === 'create') {
      const form = wrapper.findComponent({ name: 'TrainingProjectFormDialog' })
      form.vm.$emit('update:form', { name: '创建', pool_total_gpu_hours: '1', description: '', slug: '', agent_auto_approve_threshold_gpu_hours: '', default_image: '', group_id: '' })
      await flushPromises()
      form.vm.$emit('submit')
    } else {
      wrapper.findComponent(ProjectRowActions).vm.$emit('delete')
      await flushPromises()
      wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' }).vm.$emit('confirm')
    }
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
    finish({ status: 1, data: { deleted: true } })
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
  })

  it('重复创建事件只发送一次请求，并携带可重试的幂等键', async () => {
    let finish!: (value: unknown) => void
    const post = vi.fn(() => new Promise(resolve => { finish = resolve }))
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 0, total: 0, list: [] } }), post, true)
    await flushPromises()
    const form = wrapper.findComponent({ name: 'TrainingProjectFormDialog' })
    form.vm.$emit('update:form', { name: '重复创建', slug: '', description: '', pool_total_gpu_hours: '1', agent_auto_approve_threshold_gpu_hours: '', default_image: '', group_id: '' })
    await flushPromises()
    form.vm.$emit('submit')
    form.vm.$emit('submit')
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][2]).toMatchObject({
      headers: { 'Idempotency-Key': expect.any(String) },
      suppressErrorToast: true,
    })
    finish({ status: 1, data: { id: 'created' } })
    await flushPromises()
    wrapper.unmount()
  })

  it('刷新后晚到的旧响应不能覆盖新项目列表', async () => {
    let old!: (value: unknown) => void
    const get = vi.fn().mockImplementationOnce(() => new Promise(resolve => { old = resolve }))
      .mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 1, total: 1, list: [{ id: 'new', name: '最新项目' }] } })
    const wrapper = await mountProjects(get)
    await wrapper.get('.training-projects__toolbar-action').trigger('click')
    await flushPromises()
    old({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 1, total: 1, list: [{ id: 'old', name: '过时项目' }] } })
    await flushPromises()
    expect(wrapper.text()).toContain('最新项目')
    expect(wrapper.text()).not.toContain('过时项目')
    wrapper.unmount()
  })
  it('三端共享动作组件，观察者的伪造删除事件不能打开确认', async () => {
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 1, total: 1, list: [{
      id: 'a932d74e-9376-4aba-8e59-7d6eccf14f89', name: '只读项目', can_manage_project: false,
    }] } }))
    await flushPromises()
    const actions = wrapper.findAllComponents(ProjectRowActions)
    expect(actions).toHaveLength(3)
    for (const action of actions) {
      expect(action.props('canManage')).toBe(false)
      action.vm.$emit('delete')
    }
    await flushPromises()
    expect(wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' }).props('modelValue')).toBe(false)
    wrapper.unmount()
  })

  it('可管理项目的删除事件只打开原确认，不直接发删除请求', async () => {
    const post = vi.fn()
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 1, total: 1, list: [{
      id: 'a932d74e-9376-4aba-8e59-7d6eccf14f89', name: '可管理项目', can_manage_project: true,
    }] } }), post)
    await flushPromises()
    wrapper.findComponent(ProjectRowActions).vm.$emit('delete')
    await flushPromises()
    const dialog = wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' })
    expect(dialog.props('modelValue')).toBe(true)
    expect(dialog.props('projectName')).toBe('可管理项目')
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each(['revoked', 'removed'])('确认前%s时不发送删除请求', async state => {
    const item = { id: 'a932d74e-9376-4aba-8e59-7d6eccf14f89', name: '项目', can_manage_project: true }
    let rows = [item]
    const get = vi.fn(async () => ({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: rows.length ? 1 : 0, total: rows.length, list: rows } }))
    const post = vi.fn()
    const wrapper = await mountProjects(get, post, true)
    await flushPromises()
    wrapper.findComponent(ProjectRowActions).vm.$emit('delete')
    await flushPromises()
    rows = state === 'removed' ? [] : [{ ...item, can_manage_project: false }]
    await wrapper.get('.training-projects__toolbar-action').trigger('click')
    await flushPromises()
    wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' }).vm.$emit('confirm')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('确认删除在途时重复事件仅发一次原审批请求', async () => {
    let resolve!: (value: unknown) => void
    const pending = new Promise<unknown>(yes => { resolve = yes })
    const post = vi.fn().mockReturnValue(pending)
    const wrapper = await mountProjects(vi.fn().mockResolvedValue({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 1, total: 1, list: [{
      id: 'a932d74e-9376-4aba-8e59-7d6eccf14f89', name: '项目', can_manage_project: true,
    }] } }), post, true)
    await flushPromises()
    wrapper.findComponent(ProjectRowActions).vm.$emit('delete')
    await flushPromises()
    const dialog = wrapper.findComponent({ name: 'TrainingProjectDeleteDialog' })
    dialog.vm.$emit('confirm')
    dialog.vm.$emit('confirm')
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1]).toEqual({ approval_token: '' })
    resolve({ status: 1, data: { deleted: false } })
    await flushPromises()
    wrapper.unmount()
  })

  it('keeps service failure separate from the verified empty state and exposes retry', async () => {
    const get = vi.fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ status: 1, data: { currentPage: 1, pageSize: 200, maxPage: 0, total: 0, list: [] } })
    const wrapper = await mountProjects(get)

    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toContain('无法加载训练项目')
    expect(wrapper.text()).not.toContain('还没有训练项目')

    await wrapper.find('[role="alert"] button').trigger('click')
    await flushPromises()

    expect(get).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('还没有训练项目')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })
})
