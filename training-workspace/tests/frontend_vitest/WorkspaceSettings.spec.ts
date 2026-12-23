import { mount } from '@vue/test-utils'
import { expect, it } from 'vitest'
import WorkspaceSettings from '../../frontend/WorkspaceSettings.vue'

const environment = 'plugin.training-workspace.workspace.environment.manage'
const ai = 'plugin.training-workspace.workspace.inference.use'

function render(permissions: string[]) {
  return mount(WorkspaceSettings, {
    global: {
      provide: {
        pluginFrontendHost: { hasPermission: (code: string) => permissions.includes(code) },
      },
      stubs: {
        VTabs: { template: '<div><slot /></div>' },
        VTab: { props: ['value'], template: `<button @click="$parent.$emit('update:modelValue', value)"><slot /></button>` },
        WorkspaceEnvironmentSettings: { template: '<div>environment</div>' },
        WorkspaceManager: { template: '<div>sessions</div>' },
        WorkspaceAiGovernance: { template: '<div>ai</div>' },
      },
    },
  })
}

it('keeps the configuration permission and filters each workspace tab', () => {
  expect(render([ai, 'plugin.manage']).text()).toBe('')
  expect(render([environment]).text()).toBe('environment')
  expect(render([environment, ai]).text()).not.toContain('编辑会话运行管理')
  expect(render([environment, 'plugin.manage']).text()).not.toContain('工作区 AI 与扩展')
})

it('opens the selected tool and preserves the environment draft component', async () => {
  const wrapper = render([environment, 'plugin.manage', ai])
  const tabs = wrapper.findAll('button')
  expect(tabs.map(tab => tab.text())).toEqual(['工作区环境设置', '编辑会话运行管理', '工作区 AI 与扩展'])
  await tabs[1].trigger('click')
  expect(wrapper.text()).toContain('sessions')
  await tabs[2].trigger('click')
  expect(wrapper.text()).toContain('ai')
  expect(wrapper.text()).not.toContain('sessions')
  expect(wrapper.text()).toContain('environment')
})
