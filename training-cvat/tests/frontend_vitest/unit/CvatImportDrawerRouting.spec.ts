import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it, vi } from 'vitest'
import CvatImportRuns from '../../../frontend/CvatImportRuns.vue'

describe('CVAT临时详情的真实Vuetify路由行为', () => {
  it('写入run query不会自动关闭抽屉，浏览器历史仍能关闭和恢复', async () => {
    const projectId = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
    const id = '94802e79-a693-4351-9603-b4a8975eaca1'
    const path = `/plugins/training-cvat/projects/${projectId}/imports`
    const router = createRouter({ history: createMemoryHistory(), routes: [path, path + '/new', path + '/:runId']
      .map(routePath => ({ path: routePath, component: { render: () => null } })) })
    await router.push(path)
    await router.isReady()
    const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, { default: () => h(CvatImportRuns, { projectId }) }) }), {
      global: { plugins: [router, createVuetify({ components })], provide: {
        httpClient: { get: vi.fn().mockResolvedValue({ items: [{ id, project_id: projectId, source_kind: 'task', source_id: 19,
          dataset_name: '道路数据集', source_name_snapshot: '道路标注', template_id: 'ultralytics-yolo-detect',
          requested_version: 'v1', status: 'failed', progress: 64 }] }) },
        pluginFrontendHost: { hasPermission: () => true, notify: vi.fn() },
      } },
    })
    await flushPromises()
    const button = wrapper.findAll('.cvat-runs__table button').find(item => item.text().includes('查看原因并处理'))
    expect(button).toBeDefined()
    const selected = new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => { remove(); reject(new Error('Run selection navigation did not complete')) }, 1000)
      const remove = router.afterEach(to => {
        if (to.query.run !== id.replaceAll('-', '')) return
        clearTimeout(timer)
        remove()
        resolve()
      })
    })
    await button?.trigger('click')
    await selected
    await flushPromises()
    expect(router.currentRoute.value.query.run).toBe(id.replaceAll('-', ''))
    expect(wrapper.getComponent(components.VNavigationDrawer).props('modelValue')).toBe(true)
    await router.push({ path, query: {} })
    await flushPromises()
    expect(wrapper.findComponent(components.VNavigationDrawer).exists()).toBe(false)
    await new Promise<void>(resolve => {
      const remove = router.afterEach(() => { remove(); resolve() })
      router.back()
    })
    await flushPromises()
    expect(router.currentRoute.value.query.run).toBe(id.replaceAll('-', ''))
    expect(wrapper.findComponent(components.VNavigationDrawer).exists()).toBe(true)
    expect(wrapper.getComponent(components.VNavigationDrawer).props('modelValue')).toBe(true)
    wrapper.unmount()
  })
})
