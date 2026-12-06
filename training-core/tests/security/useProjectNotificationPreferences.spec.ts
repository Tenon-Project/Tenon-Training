import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useProjectNotificationPreferences } from '../../frontend/composables/useProjectNotificationPreferences.ts'
import { parseProjectNotificationPreferences } from '../../frontend/composables/projectNotificationPreferences.ts'

const { get, post, success } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), success: vi.fn() }))
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ showSuccess: success, apiCall: (request: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => request({ get, post }) }) }))
vi.mock('../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
const project = 'f0050000-0000-4000-8000-000000000001'
const prefs = { id: 'f0050000-0000-4000-8000-000000000002', project_id: project, user_id: 1, enabled: false, channels: ['webhook'], alert_types: ['job.failed'], quiet_hours: { start: '22:00', end: '08:00' }, rate_limit_seconds: 600, muted_until: null }
function harness() {
  const projectId = ref(project), ready = ref(true), active = ref(true)
  let preferences!: ReturnType<typeof useProjectNotificationPreferences>
  const wrapper = mount(defineComponent({ setup() { preferences = useProjectNotificationPreferences({ projectId, ready, active }); return () => h('div') } }))
  return { preferences, projectId, ready, active, wrapper }
}
beforeEach(() => { get.mockReset().mockResolvedValue(prefs); post.mockReset().mockResolvedValue(prefs); success.mockReset() })
describe('项目个人通知偏好边界', () => {
  it.each(['project', 'permission'])('已派发写在%s ABA中止后不把提交前旧值永久缓存', async mode => {
    let server = { ...prefs }
    get.mockImplementation(async () => server)
    post.mockImplementation((_url, _body, config) => new Promise((_resolve, reject) => { config.signal.addEventListener('abort', () => reject(new Error('aborted'))) }))
    const ctx = harness(); await flushPromises(); ctx.preferences.draft.value!.enabled = true
    const pending = ctx.preferences.save()
    if (mode === 'project') { ctx.projectId.value = 'another'; ctx.projectId.value = project }
    else { ctx.ready.value = false; ctx.ready.value = true }
    await pending; await flushPromises()
    expect(ctx.preferences.draft.value!.enabled).toBe(false)
    server = { ...prefs, enabled: true }
    const reads = get.mock.calls.length
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(reads + 1); expect(ctx.preferences.draft.value!.enabled).toBe(true)
    expect(success).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('Tab切换不取消已派发写，等服务端完成后才对账并缓存新偏好', async () => {
    let server = { ...prefs }, commit!: () => void
    get.mockImplementation(async () => server)
    post.mockImplementation((_url, _body, config) => new Promise((resolve, reject) => {
      config.signal.addEventListener('abort', () => reject(new Error('aborted')))
      commit = () => { server = { ...prefs, enabled: true }; resolve(server) }
    }))
    const ctx = harness(); await flushPromises(); ctx.preferences.draft.value!.enabled = true
    const pending = ctx.preferences.save()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1); expect(ctx.preferences.saving.value).toBe(true)
    commit(); await pending; await flushPromises()
    expect(ctx.preferences.draft.value!.enabled).toBe(true)
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(2); expect(success).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })

  it('传输失败后不能把服务端尚未提交时的旧值长期缓存', async () => {
    let server = { ...prefs }
    get.mockImplementation(async () => server)
    const ctx = harness(); await flushPromises(); ctx.preferences.draft.value!.enabled = true
    post.mockRejectedValueOnce(new Error('connection lost'))
    await ctx.preferences.save()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(ctx.preferences.draft.value!.enabled).toBe(false)
    server = { ...prefs, enabled: true }
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(3); expect(ctx.preferences.draft.value!.enabled).toBe(true)
    ctx.wrapper.unmount()
  })
  it('已完成失败保留真实错误，Tab往返不当作重试', async () => {
    get.mockRejectedValueOnce(new Error('offline'))
    const ctx = harness(); await flushPromises()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1); expect(ctx.preferences.state.value).toBe('error')
    ctx.wrapper.unmount()
  })
  it('同项目往返保留已读偏好，不重读且丢弃已确认离开的未保存草稿', async () => {
    const ctx = harness(); await flushPromises()
    ctx.preferences.draft.value!.enabled = true
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(ctx.preferences.draft.value!.enabled).toBe(false)
    await ctx.preferences.load(); expect(get).toHaveBeenCalledTimes(2)
    ctx.wrapper.unmount()
  })

  it('主动刷新中离开会作废旧读取，返回后重新读而非保留空数据', async () => {
    const ctx = harness(); await flushPromises()
    let complete!: (value: unknown) => void
    get.mockImplementationOnce(() => new Promise(done => { complete = done }))
    const pending = ctx.preferences.load()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(3)
    complete({ ...prefs, enabled: true }); await pending
    expect(ctx.preferences.draft.value!.enabled).toBe(false)
    ctx.wrapper.unmount()
  })
  it('直接进入设置只读一次真实偏好，保存不携带内部身份字段', async () => {
    const ctx = harness(); await flushPromises()
    expect(get).toHaveBeenCalledTimes(1); expect(ctx.preferences.draft.value).toMatchObject({ enabled: false, channels: ['webhook'], rate_limit_seconds: 600 })
    await ctx.preferences.save(); expect(post.mock.calls[0]![1]).toEqual({ enabled: false, channels: ['webhook'], alert_types: ['job.failed'], quiet_hours: { start: '22:00', end: '08:00' }, rate_limit_seconds: 600 })
    expect(success).toHaveBeenCalledTimes(1); ctx.wrapper.unmount()
  })
  it.each([null, {}, { ...prefs, project_id: 'f0050000-0000-4000-8000-000000000099' }, { ...prefs, channels: ['email'] }, { ...prefs, rate_limit_seconds: 59 }, { ...prefs, quiet_hours: { start: '25:00' } }])('坏响应%j禁止保存', async value => {
    get.mockResolvedValue(value); const ctx = harness(); await flushPromises()
    expect(ctx.preferences.state.value).toBe('error'); expect(ctx.preferences.draft.value).toBeNull()
    await ctx.preferences.save(); expect(post).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('网络失败重试与403保持不同状态', async () => {
    get.mockRejectedValueOnce(new Error('Offline')); const ctx = harness(); await flushPromises()
    expect(ctx.preferences.state.value).toBe('error'); await ctx.preferences.load(); expect(ctx.preferences.state.value).toBe('available')
    get.mockRejectedValueOnce({ status: 403 }); await ctx.preferences.load(); expect(ctx.preferences.state.value).toBe('forbidden'); ctx.wrapper.unmount()
  })
  it('重复加载单GET，项目ABA和卸载隔离迟到回写', async () => {
    const pending: Array<(value: unknown) => void> = []
    get.mockImplementation(() => new Promise(resolve => pending.push(resolve)))
    const ctx = harness(); await ctx.preferences.load(); expect(get).toHaveBeenCalledTimes(1)
    const signal = get.mock.calls[0]![1].signal as AbortSignal
    ctx.projectId.value = 'f0050000-0000-4000-8000-000000000099'; ctx.projectId.value = project
    expect(signal.aborted).toBe(true); pending[0]!(prefs); await flushPromises(); expect(ctx.preferences.draft.value).toBeNull()
    pending[2]!(prefs); await flushPromises(); expect(ctx.preferences.draft.value?.enabled).toBe(false)
    ctx.wrapper.unmount(); pending[1]!(prefs); await flushPromises(); expect(ctx.preferences.draft.value).toBeNull()
  })
  it('重复保存单POST，权限ABA/离开后无迟到成功提示', async () => {
    let resolve!: (value: unknown) => void
    post.mockImplementation(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); const task = ctx.preferences.save()
    await ctx.preferences.save(); expect(post).toHaveBeenCalledTimes(1)
    ctx.ready.value = false; ctx.ready.value = true; ctx.active.value = false
    expect((post.mock.calls[0]![2].signal as AbortSignal).aborted).toBe(true)
    resolve(prefs); await task; expect(success).not.toHaveBeenCalled(); expect(ctx.preferences.draft.value).toBeNull(); ctx.wrapper.unmount()
  })
  it('在途保存离页重入仍不并发，旧写结束后重新读取', async () => {
    let resolve!: (value: unknown) => void
    post.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); const task = ctx.preferences.save()
    ctx.active.value = false; ctx.active.value = true
    expect(ctx.preferences.saving.value).toBe(true); await ctx.preferences.save(); expect(post).toHaveBeenCalledTimes(1)
    resolve(prefs); await task; await flushPromises()
    expect(get).toHaveBeenCalledTimes(2); expect(ctx.preferences.state.value).toBe('available'); expect(ctx.preferences.saving.value).toBe(false)
    expect(success).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('非法频率/时间不提交，网络失败保留草稿可重试', async () => {
    const ctx = harness(); await flushPromises(); ctx.preferences.draft.value!.rate_limit_seconds = 0
    await ctx.preferences.save(); expect(post).not.toHaveBeenCalled()
    ctx.preferences.draft.value!.rate_limit_seconds = 600; ctx.preferences.draft.value!.quiet_hours.start = '99:00'
    await ctx.preferences.save(); expect(post).not.toHaveBeenCalled()
    ctx.preferences.draft.value!.quiet_hours.start = '22:00'; post.mockRejectedValueOnce(new Error('Offline'))
    await ctx.preferences.save(); expect(ctx.preferences.saveError.value).toBe(true); expect(ctx.preferences.draft.value?.rate_limit_seconds).toBe(600)
    await ctx.preferences.save(); expect(ctx.preferences.saveError.value).toBe(false); ctx.wrapper.unmount()
  })
  it('保存响应跨用户、空响应均不显示成功', async () => {
    const ctx = harness(); await flushPromises()
    post.mockResolvedValueOnce({ ...prefs, user_id: 2 }); await ctx.preferences.save()
    post.mockResolvedValueOnce(null); await ctx.preferences.save()
    expect(success).not.toHaveBeenCalled(); expect(ctx.preferences.saveError.value).toBe(true); ctx.wrapper.unmount()
  })
  it('撤权与离开设置取消GET，恢复后重新读取', async () => {
    get.mockImplementation(() => new Promise(() => {})); const ctx = harness(), signal = get.mock.calls[0]![1].signal as AbortSignal
    ctx.ready.value = false; expect(signal.aborted).toBe(true); ctx.active.value = false; ctx.ready.value = true
    expect(get).toHaveBeenCalledTimes(1); ctx.active.value = true; expect(get).toHaveBeenCalledTimes(2)
    const nextSignal = get.mock.calls[1]![1].signal as AbortSignal; ctx.wrapper.unmount(); expect(nextSignal.aborted).toBe(true)
  })
  it.each([{ ...prefs, quiet_hours: { start: '22:00', timezone: 'UTC' } }, { ...prefs, alert_types: ['unknown'] }, { ...prefs, user_id: 0 }])('拒绝非法字段值%j', value => { expect(() => parseProjectNotificationPreferences(value, project)).toThrow() })
})
