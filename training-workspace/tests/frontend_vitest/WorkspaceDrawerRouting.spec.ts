import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it } from 'vitest'
import WorkspaceSessionDetailDrawer from '../../frontend/components/WorkspaceSessionDetailDrawer.vue'

describe('会话详情的真实Vuetify路由行为', () => {
  it('仅更新详情query不能由抽屉自动清除受控打开状态', async () => {
    const path = '/plugins/training-workspace/sessions'
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path, component: { render: () => null } }] })
    await router.push(path)
    await router.isReady()
    const open = ref(true)
    const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(WorkspaceSessionDetailDrawer, {
      modelValue: open.value, 'onUpdate:modelValue': (value: boolean) => { open.value = value },
      compactMobile: false, panel: 'operations', workspace: null, loading: false, error: '', operations: [],
      trafficSummary: null, nowMs: 0, formatTime: (value: string | null) => value || '',
      formatBytes: (value: number) => String(value), formatDuration: (value: number) => String(value),
    }) }) }), { global: { plugins: [router, createVuetify({ components })] } })
    await flushPromises()
    await router.push({ path, query: { workspace: '94802e79-a693-4351-9603-b4a8975eaca1', panel: 'operations' } })
    await flushPromises()
    expect(open.value).toBe(true)
    expect(wrapper.getComponent(components.VNavigationDrawer).props('modelValue')).toBe(true)
    wrapper.unmount()
  })
})
