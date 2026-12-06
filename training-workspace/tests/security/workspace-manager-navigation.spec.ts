import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it } from 'vitest'
import { parseWorkspaceManagerQuery, useWorkspaceManagerNavigation, workspaceManagerQuery } from '../../frontend/composables/useWorkspaceManagerNavigation.ts'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const workspace = '76805f10-386a-46b1-b94e-eddf28a813b4'

async function harness(url = '/sessions') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/sessions', component: { template: '<div />' } }] })
  await router.push(url)
  let navigation!: ReturnType<typeof useWorkspaceManagerNavigation>
  const wrapper = mount(defineComponent({ setup() { navigation = useWorkspaceManagerNavigation(); return () => h('div') } }), { global: { plugins: [router] } })
  await flushPromises()
  return { router, navigation, wrapper }
}

describe('管理员会话路由状态', () => {
  it('重复、畸形与未知枚举不恢复为可操作详情', () => {
    const state = parseWorkspaceManagerQuery({ projectId: ['other', project], ownerId: ['7', '8'], state: 'administrator',
      activity: 'billing', q: 'x'.repeat(201), page: '-1', pageSize: '100000', workspace: ['bad', workspace], panel: 'delete' })
    expect(workspaceManagerQuery(state)).toEqual({})
    expect(state.page).toBe(1)
    expect(state.panel).toBe('')
  })

  it('紧凑UUID归一，正常筛选分页与只读详情完整往返', () => {
    const state = parseWorkspaceManagerQuery({ projectId: project.replaceAll('-', ''), ownerId: '7', state: 'stopped', activity: '30d',
      q: 'vision', page: '2', pageSize: '20', workspace: workspace.replaceAll('-', ''), panel: 'operations' })
    expect(workspaceManagerQuery(state)).toEqual({ projectId: project, ownerId: '7', state: 'stopped', activity: '30d', q: 'vision', page: '2', pageSize: '20', workspace, panel: 'operations' })
  })

  it('推入详情、后退关闭、前进恢复，刷新初始解析保持相同目标', async () => {
    const { router, navigation, wrapper } = await harness('/sessions?state=stopped')
    navigation.open('operations', workspace)
    await flushPromises()
    expect(router.currentRoute.value.query.workspace).toBe(workspace)
    expect(router.currentRoute.value.query.panel).toBe('operations')
    router.back()
    await flushPromises()
    expect(navigation.state.panel).toBe('')
    router.forward()
    await flushPromises()
    expect(navigation.state.panel).toBe('operations')
    expect(parseWorkspaceManagerQuery(router.currentRoute.value.query)).toEqual({ ...navigation.state })
    wrapper.unmount()
  })

  it('失效目录选择和越界页修复当前历史项，后退不陷入修复循环', async () => {
    const { router, navigation, wrapper } = await harness('/sessions?projectId=' + project + '&ownerId=7&page=999')
    navigation.reconcile([], [], 0, 10)
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({})
    expect(navigation.state.project).toBe('all')
    expect(navigation.state.owner).toBe('all')
    expect(navigation.state.page).toBe(1)
    wrapper.unmount()
  })

  it('停止深链只提供已校验目标并消费动作，不新增自动提交', async () => {
    const { router, navigation, wrapper } = await harness('/sessions?action=stop&workspace=' + workspace + '&state=running')
    expect(navigation.consumeStopTarget()).toBe(workspace)
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ state: 'running' })
    expect(navigation.consumeStopTarget()).toBeNull()
    wrapper.unmount()
  })
})
