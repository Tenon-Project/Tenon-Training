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

it('shows only the independently permissioned AI configuration', () => {
  expect(render([ai, 'plugin.manage']).text()).toBe('ai')
  expect(render([environment]).text()).toBe('')
  expect(render([environment, 'plugin.manage']).text()).toBe('')
  expect(render([environment, 'plugin.manage', ai]).text()).toBe('ai')
  expect(render([]).text()).toBe('')
})
