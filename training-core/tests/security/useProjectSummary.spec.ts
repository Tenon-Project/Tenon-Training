import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useProjectSummary } from '../../frontend/composables/useProjectSummary.ts'
import { parseProjectMembers } from '../../frontend/composables/projectSummaryParsers.ts'

const get = vi.hoisted(() => vi.fn())
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ apiCall: (request: (client: { get: typeof get }) => Promise<unknown>) => request({ get }) }) }))
const project = 'f0050000-0000-4000-8000-000000000001', repositoryId = 'f0050000-0000-4000-8000-000000000002'
const repository = { id: repositoryId, project_id: project, url: 'https://example.invalid/repo.git', credential_ref: '', default_branch: 'main', status: 'active', created_at: null, updated_at: null }
const member = { user_id: 1, username: 'Member', user: { id: 1, username: 'Member', display_name: 'Member' }, role: 'developer', joined_at: null }
function response(url: string) { return { list: url.includes('code-repositories') ? [repository] : [member] } }
function harness() {
  const projectId = ref(project), ready = ref(true)
  let summary!: ReturnType<typeof useProjectSummary>
  const wrapper = mount(defineComponent({ setup() { summary = useProjectSummary({ projectId, ready }); return () => h('div') } }))
  return { summary, projectId, ready, wrapper }
}
beforeEach(() => { get.mockReset() })
describe('项目摘要读取隔离与解析', () => {
  it('只读成功资源和身份，不读取Secret或再次请求项目', async () => {
    get.mockImplementation(async url => response(url)); const ctx = harness()
    await Promise.all([ctx.summary.loadCode(), ctx.summary.loadMembers()])
    expect(ctx.summary.codeState.value).toBe('available'); expect(ctx.summary.memberState.value).toBe('available')
    expect(ctx.summary.members.value[0]!.user?.display_name).toBe('Member')
    expect(get).toHaveBeenCalledTimes(2); expect(get.mock.calls.some(([url]) => url.includes('secrets'))).toBe(false)
    ctx.wrapper.unmount()
  })
  it.each([null, {}, { list: [{ ...repository, project_id: 'f0050000-0000-4000-8000-000000000099' }] }, { list: [{ ...repository, project_id: `${project}-` }] }, { list: [repository, { ...repository, id: repositoryId.replaceAll('-', '').toUpperCase() }] }])('无效代码响应%j归失败而非空态', async value => {
    get.mockImplementation(async url => url.includes('code-repositories') ? value : { list: [repository] })
    const ctx = harness(); await ctx.summary.loadCode(); expect(ctx.summary.codeState.value).toBe('error'); expect(ctx.summary.repositories.value).toEqual([])
    ctx.wrapper.unmount()
  })
  it('代码失败不阻断成员，局部重试恢复真实内容', async () => {
    let failed = true
    get.mockImplementation(async url => { if (failed && url.includes('code-repositories')) throw new Error('Offline'); return response(url) })
    const ctx = harness(); await Promise.all([ctx.summary.loadCode(), ctx.summary.loadMembers()])
    expect(ctx.summary.codeState.value).toBe('error'); expect(ctx.summary.memberState.value).toBe('available')
    failed = false; await ctx.summary.loadCode(); expect(ctx.summary.repositories.value).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it('403与成功空集合保持不同状态', async () => {
    get.mockRejectedValueOnce({ status: 403 }); const ctx = harness(); await ctx.summary.loadMembers()
    expect(ctx.summary.memberState.value).toBe('forbidden')
    get.mockResolvedValue({ list: [] }); await Promise.all([ctx.summary.loadCode(), ctx.summary.loadMembers()])
    expect(ctx.summary.codeState.value).toBe('available'); expect(ctx.summary.memberState.value).toBe('available')
    ctx.wrapper.unmount()
  })
  it('项目A→B→A、读取权限撤销恢复与卸载均取消旧回写', async () => {
    const pending: Array<(value: unknown) => void> = []
    get.mockImplementation(() => new Promise(resolve => pending.push(resolve)))
    const ctx = harness(), task = ctx.summary.loadCode()
    const signal = get.mock.calls[0]![1].signal as AbortSignal
    ctx.projectId.value = 'another'; ctx.projectId.value = project; ctx.ready.value = false; ctx.ready.value = true
    expect(signal.aborted).toBe(true)
    pending[0]!({ list: [repository] }); await task
    expect(ctx.summary.repositories.value).toEqual([]); expect(ctx.summary.codeLoading.value).toBe(false)
    void ctx.summary.loadMembers(); const memberSignal = get.mock.calls[1]![1].signal as AbortSignal
    ctx.wrapper.unmount(); expect(memberSignal.aborted).toBe(true); pending[1]!({ list: [member] }); await flushPromises()
    expect(ctx.summary.members.value).toEqual([])
  })
  it.each([null, {}, { list: [member, member] }, { list: [{ ...member, user: { id: 2 } }] }, { list: [{ ...member, role: 'superuser' }] }])('非法成员响应%j不丢弃坏行并伪成功', value => {
    expect(() => parseProjectMembers(value)).toThrow()
  })
})
