import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cvatImportQuery, cvatRunId, parseCvatImportQuery, useCvatImportNavigation } from '../../../frontend/composables/useCvatImportNavigation.ts'

const path = '/plugins/training-cvat/projects/90fd3c0f-a3cb-41da-b07c-25e0e06629bb/imports'
const run = '94802e79-a693-4351-9603-b4a8975eaca1'
async function harness(query = '') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path, component: { render: () => null } }] })
  await router.push(path + query)
  await router.isReady()
  let navigation!: ReturnType<typeof useCvatImportNavigation>
  const wrapper = mount(defineComponent({ setup() { navigation = useCvatImportNavigation(); return () => h('div') } }), { global: { plugins: [router] } })
  return { router, navigation, wrapper }
}
afterEach(() => vi.useRealTimers())

describe('CVAT列表导航', () => {
  it('解析有效筛选/页长/资源/排序并支持UUID两种格式', () => {
    const parsed = parseCvatImportQuery({ q: ' 道路 ', status: 'failed', page: '2', pageSize: '25', run, sort: 'progress', order: 'desc' })
    expect(parsed).toEqual({ search: '道路', status: 'failed', page: 2, pageSize: 25, run: run.replaceAll('-', ''), sort: 'progress', order: 'desc' })
    expect(cvatImportQuery(parsed)).toEqual({ q: '道路', status: 'failed', page: '2', pageSize: '25', run: run.replaceAll('-', ''), sort: 'progress', order: 'desc' })
    expect(cvatRunId(run.toUpperCase())).toBe(cvatRunId(run.replaceAll('-', '')))
    expect(parseCvatImportQuery({ pageSize: '-1' }).pageSize).toBe(-1)
  })

  it('数组/越界/非法枚举/路径/未知动作不能成为导航状态', () => {
    expect(parseCvatImportQuery({ q: ['x'], status: 'delete', page: '-2', pageSize: '1', run: '../../delete', sort: 'secret', order: 'drop', action: 'cancel' }))
      .toEqual(parseCvatImportQuery({}))
    expect(parseCvatImportQuery({ q: 'x'.repeat(201), page: '1000000', run: [run] })).toEqual(parseCvatImportQuery({}))
  })

  it('搜索防抖写URL，随后打开详情保留最新搜索及状态', async () => {
    const { navigation, router, wrapper } = await harness()
    vi.useFakeTimers()
    navigation.setSearch('道路')
    await nextTick()
    navigation.setStatus('failed')
    navigation.open(run)
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ q: '道路', status: 'failed', run: run.replaceAll('-', '') })
    wrapper.unmount()
  })

  it('详情关闭/后退/前进恢复相同资源，外部query同步控件', async () => {
    const { navigation, router, wrapper } = await harness('?status=failed&pageSize=25')
    navigation.open(run)
    await flushPromises()
    expect(router.currentRoute.value.query.run).toBe(run.replaceAll('-', ''))
    navigation.close()
    await flushPromises()
    expect(router.currentRoute.value.query.run).toBeUndefined()
    router.back()
    await flushPromises()
    expect(navigation.state.run).toBe(run.replaceAll('-', ''))
    router.forward()
    await flushPromises()
    expect(navigation.state.run).toBe('')
    await router.replace({ path, query: { q: '检测', pageSize: '-1', sort: 'source_name_snapshot', order: 'desc' } })
    expect(navigation.state.search).toBe('检测')
    expect(navigation.state.pageSize).toBe(-1)
    expect(navigation.sortBy.value).toEqual([{ key: 'source_name_snapshot', order: 'desc' }])
    wrapper.unmount()
  })

  it('超出页面或不在当前列表的资源由replace修复，不产生新历史', async () => {
    const { navigation, router, wrapper } = await harness('?page=99&run=' + run)
    const push = vi.spyOn(router, 'push')
    const replace = vi.spyOn(router, 'replace')
    navigation.reconcile(3, [])
    await flushPromises()
    expect(navigation.state.page).toBe(1)
    expect(navigation.state.run).toBe('')
    expect(replace).toHaveBeenCalledTimes(1)
    expect(push).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('卸载取消未提交的搜索URL写入', async () => {
    const { navigation, router, wrapper } = await harness()
    vi.useFakeTimers()
    const replace = vi.spyOn(router, 'replace')
    navigation.setSearch('道路')
    await nextTick()
    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(500)
    expect(replace).not.toHaveBeenCalled()
  })
})
