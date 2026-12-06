import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import ProjectToolsMenu from '../../frontend/components/ProjectToolsMenu.vue'

const { push } = vi.hoisted(() => ({ push: vi.fn().mockResolvedValue(undefined) }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push }) }))

const projectId = '3479c761-411f-41dc-8987-6ad6fec44079'
const anotherProjectId = '99b663df-c977-4f4f-b828-744dbfd2824c'
const stubs = {
  VMenu: { props: ['modelValue'], emits: ['update:modelValue'], template: `<div>
    <slot name="activator" :props="{ onClick: () => $emit('update:modelValue', !modelValue) }" />
    <section v-if="modelValue"><slot /></section></div>` },
  VBtn: { props: ['disabled'], template: '<button v-bind="$attrs" :disabled="disabled"><slot /></button>' },
  VList: { template: '<nav><slot /></nav>' },
  VListItem: { props: ['title', 'value', 'disabled'], emits: ['click'],
    template: '<button :data-tool="value" :disabled="disabled" @click="$emit(\'click\')">{{ title }}</button>' },
}

/** 构造具有实时权限快照的项目菜单。 */
function harness(granted: string[], readable = true, id = projectId) {
  push.mockReset().mockResolvedValue(undefined)
  const permissions = ref(granted.map(permission => `plugin.training-core.${permission}`))
  const notify = vi.fn()
  const wrapper = mount(ProjectToolsMenu, { props: { projectId: id, readable }, global: { stubs, provide: {
    pluginFrontendHost: { notify, hasPermission: (permission: string) => permissions.value.includes(permission) },
    pluginSDK: { i18n: (key: string) => key },
  } } })
  return { wrapper, permissions, notify }
}

describe('项目功能入口的授权与资源边界', () => {
  it('管理员可从菜单进入六个真实项目功能', async () => {
    const { wrapper } = harness(['tracking.read', 'report.read', 'model.read', 'hpo.read', 'pipeline.read', 'dataset.governance.read'])
    await wrapper.get('button').trigger('click')
    expect(wrapper.findAll('[data-tool]')).toHaveLength(6)
    await wrapper.get('[data-tool="pipelines"]').trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledExactlyOnceWith(`/plugins/training-core/projects/${projectId}/pipelines`)
  })

  it('普通读取者只看到已授权的模型入口', async () => {
    const { wrapper } = harness(['model.read'])
    await wrapper.get('button').trigger('click')
    expect(wrapper.findAll('[data-tool]')).toHaveLength(1)
    expect(wrapper.get('[data-tool="models"]').text()).toBe('training_core.modelRegistry.title')
    await wrapper.get('[data-tool="models"]').trigger('click')
    expect(push).toHaveBeenCalledExactlyOnceWith(`/plugins/training-core/projects/${projectId}/models`)
  })

  it.each([[[], true, projectId], [['model.read'], false, projectId], [['model.read'], true, 'invalid']] as const)(
    '无权限、未读取项目或非法标识不提供入口', (permissions, readable, id) => {
      const { wrapper } = harness([...permissions], readable, id)
      expect(wrapper.find('button').exists()).toBe(false)
      expect(push).not.toHaveBeenCalled()
    },
  )

  it('权限撤销后旧菜单项不能继续导航', async () => {
    const { wrapper, permissions } = harness(['model.read'])
    await wrapper.get('button').trigger('click')
    const oldItem = wrapper.get('[data-tool="models"]')
    permissions.value = []
    await oldItem.trigger('click')
    expect(push).not.toHaveBeenCalled()
  })

  it('项目切换后旧菜单项不能导航到新项目', async () => {
    const { wrapper } = harness(['model.read'])
    await wrapper.get('button').trigger('click')
    const oldItem = wrapper.get('[data-tool="models"]')
    await wrapper.setProps({ projectId: anotherProjectId })
    await oldItem.trigger('click')
    expect(push).not.toHaveBeenCalled()
  })

  it('导航失败显示本地化反馈', async () => {
    const { wrapper, notify } = harness(['model.read'])
    push.mockRejectedValueOnce(new Error('route unavailable'))
    await wrapper.get('button').trigger('click')
    await wrapper.get('[data-tool="models"]').trigger('click')
    await flushPromises()
    expect(notify).toHaveBeenCalledExactlyOnceWith('training_core.projectDetail.tools.openFailed', 'error')
  })

  it('切换项目后丢弃迟到失败并阻止重复导航', async () => {
    const { wrapper, notify } = harness(['model.read'])
    let reject!: (error: Error) => void
    push.mockReturnValueOnce(new Promise((_resolve, no) => { reject = no }))
    await wrapper.get('button').trigger('click')
    const item = wrapper.get('[data-tool="models"]')
    await item.trigger('click')
    await item.trigger('click')
    expect(push).toHaveBeenCalledTimes(1)
    await wrapper.setProps({ projectId: anotherProjectId })
    reject(new Error('old navigation failed'))
    await flushPromises()
    expect(notify).not.toHaveBeenCalled()
    expect(wrapper.get('button').attributes('disabled')).toBeUndefined()
  })

  it('组件卸载后不发送迟到导航失败通知', async () => {
    const { wrapper, notify } = harness(['model.read'])
    let reject!: (error: Error) => void
    push.mockReturnValueOnce(new Promise((_resolve, no) => { reject = no }))
    await wrapper.get('button').trigger('click')
    await wrapper.get('[data-tool="models"]').trigger('click')
    wrapper.unmount()
    reject(new Error('old route failed'))
    await flushPromises()
    expect(notify).not.toHaveBeenCalled()
  })
})
