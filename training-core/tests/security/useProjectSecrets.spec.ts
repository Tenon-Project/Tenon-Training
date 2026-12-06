import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useProjectSecrets } from '../../frontend/composables/useProjectSecrets.ts'
import { parseProjectSecret, projectSecretForm, secretValueValid } from '../../frontend/composables/projectSecrets.ts'
const { get, post, confirm, success, clipboard } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), confirm: vi.fn(), success: vi.fn(), clipboard: vi.fn() }))
vi.mock('../../frontend/composables/useTrainingApi.ts', () => ({ trainingApiErrorStatus: (error: { status?: number }) => error.status ?? null, useTrainingApi: () => ({ confirm, showSuccess: success, showError: vi.fn(), apiCall: (fn: (client: { get: typeof get; post: typeof post }) => Promise<unknown>) => fn({ get, post }) }) }))
vi.mock('../../frontend/composables/useTrainingI18n.ts', () => ({ useTrainingI18n: () => ({ t: (key: string) => key }) }))
const project = 'f0050000-0000-4000-8000-000000000001', id = 'f0050000-0000-4000-8000-000000000002'
const row = { id, project_id: project, name: 'API_TOKEN', description: 'Credential reference', host_secret_ref: `plugin-secret://training-core/project-${project}/API_TOKEN`, masked_value: 'api****test', metadata: { hidden: 'not rendered' }, expires_at: null, revoked_at: null, last_used_at: null, created_by_id: 1, updated_by_id: 1, created_at: '2026-10-11T00:00:00Z', updated_at: '2026-10-11T00:00:00Z', version: 0 }
function harness() {
  const projectId = ref(project), ready = ref(true), canManage = ref(true), active = ref(true)
  let manager!: ReturnType<typeof useProjectSecrets>
  const wrapper = mount(defineComponent({ setup() { manager = useProjectSecrets({ projectId, ready, canManage, active }); return () => h('div') } }))
  return { manager, wrapper, projectId, ready, canManage, active }
}
beforeEach(() => { get.mockReset().mockResolvedValue({ list: [row] }); post.mockReset(); confirm.mockReset().mockResolvedValue(true); success.mockReset(); clipboard.mockReset().mockResolvedValue(undefined); Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: clipboard } }) })
describe('项目Secret元数据和输入边界', () => {
  it('已派发Secret写保留完成确认，切走清明文，完成后重读新元数据', async () => {
    let exists = false, commit!: () => void
    get.mockImplementation(async () => ({ list: exists ? [row] : [] }))
    post.mockImplementation((_url, _body, config) => new Promise((resolve, reject) => {
      config.signal.addEventListener('abort', () => reject(new Error('aborted')))
      commit = () => { exists = true; resolve(row) }
    }))
    const ctx = harness(); await flushPromises()
    ctx.manager.form.value = { name: row.name, value: 'test-only-input', description: row.description }
    const pending = ctx.manager.create()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(ctx.manager.form.value.value).toBe(''); expect(ctx.manager.busy.value).toBe(true); expect(get).toHaveBeenCalledTimes(1)
    commit(); await pending; await flushPromises()
    expect(ctx.manager.items.value).toHaveLength(1)
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(2); expect(success).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it.each(['empty', 'error'])('完成的%s元数据读取不因Tab往返再次请求', async mode => {
    if (mode === 'empty') get.mockResolvedValueOnce({ list: [] })
    else get.mockRejectedValueOnce(new Error('offline'))
    const ctx = harness(); await flushPromises()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(ctx.manager.state.value).toBe(mode === 'empty' ? 'available' : 'error')
    ctx.wrapper.unmount()
  })
  it('保留元数据但切走立即清除明文，返回不重复请求', async () => {
    const ctx = harness(); await flushPromises()
    ctx.manager.form.value = { name: 'NEW_TOKEN', value: 'test-only-input', description: '' }
    ctx.active.value = false
    expect(ctx.manager.form.value.value).toBe('')
    expect(ctx.manager.canWrite.value).toBe(false)
    ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(ctx.manager.items.value).toHaveLength(1)
    expect(JSON.stringify(ctx.manager.items.value)).not.toContain('test-only-input')
    await ctx.manager.load(); expect(get).toHaveBeenCalledTimes(2)
    ctx.wrapper.unmount()
  })

  it('刷新中离页重入重读元数据并丢弃旧读取', async () => {
    const ctx = harness(); await flushPromises()
    let complete!: (value: unknown) => void
    get.mockImplementationOnce(() => new Promise(done => { complete = done }))
    const pending = ctx.manager.load()
    ctx.active.value = false; ctx.active.value = true; await flushPromises()
    expect(get).toHaveBeenCalledTimes(3)
    complete({ list: [] }); await pending
    expect(ctx.manager.items.value).toHaveLength(1)
    ctx.wrapper.unmount()
  })
  it.each(['.', '..'])('字面Secret键%s按真实协议校验而不规范化路径', name => {
    const literal = { ...row, name, host_secret_ref: `plugin-secret://training-core/project-${project}/${name}` }
    expect(parseProjectSecret(literal, project).host_secret_ref).toBe(literal.host_secret_ref)
    expect(() => parseProjectSecret({ ...literal, host_secret_ref: `plugin-secret://training-core/project-${project}/%2E` }, project)).toThrow()
  })
  it('值上限按UTF-8字节，拒绝多字节超限和孤立代理字符', () => {
    expect(secretValueValid('a'.repeat(65536))).toBe(true); expect(secretValueValid('中'.repeat(22000))).toBe(false)
    expect(secretValueValid('😀'.repeat(16384))).toBe(true); expect(secretValueValid('\uD800')).toBe(false); expect(secretValueValid('\uDC00')).toBe(false)
    expect(() => projectSecretForm({ name: row.name, value: '中'.repeat(22000), description: '' })).toThrow()
  })
  it('轮换引用保留同项目真实physical key，拒绝畸形别名', () => {
    const rotated = { ...row, host_secret_ref: `plugin-secret://training-core/project-${project}/rotation-${'a'.repeat(64)}` }
    expect(parseProjectSecret(rotated, project).host_secret_ref).toBe(rotated.host_secret_ref)
    expect(() => parseProjectSecret({ ...rotated, host_secret_ref: rotated.host_secret_ref + '/other' }, project)).toThrow()
  })
  it('投影不保留脱敏片段/metadata，更不会回显明文或内部claim', async () => {
    const parsed = parseProjectSecret(row, project)
    expect(parsed).not.toHaveProperty('masked_value'); expect(parsed).not.toHaveProperty('metadata')
    expect(() => parseProjectSecret({ ...row, value: 'plaintext' }, project)).toThrow()
    expect(() => parseProjectSecret({ ...row, host_claim_token: 'internal' }, project)).toThrow()
    const ctx = harness(); await flushPromises(); await ctx.manager.copyReference(id)
    expect(clipboard).toHaveBeenCalledWith(row.host_secret_ref); expect(JSON.stringify(ctx.manager.items.value)).not.toContain('api****test'); ctx.wrapper.unmount()
  })
  it.each([null, {}, { list: [row, row] }, { list: [{ ...row, project_id: 'f0050000-0000-4000-8000-000000000099' }] }, { list: [{ ...row, host_secret_ref: 'plugin-secret://training-core/project-f0050000-0000-4000-8000-000000000099/API_TOKEN' }] }, { list: [{ ...row, created_at: 'bad' }] }])('坏集合%j不冒充空数据且不能写', async value => {
    get.mockResolvedValue(value); const ctx = harness(); await flushPromises(); expect(ctx.manager.state.value).toBe('error'); expect(ctx.manager.items.value).toEqual([]); await ctx.manager.remove(id); expect(post).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('读取失败/403/真实空态分离，局部重试恢复', async () => {
    get.mockRejectedValueOnce({ status: 403 }); const ctx = harness(); await flushPromises(); expect(ctx.manager.state.value).toBe('forbidden')
    get.mockResolvedValueOnce({ list: [] }); await ctx.manager.load(); expect(ctx.manager.state.value).toBe('available')
    get.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.load(); expect(ctx.manager.state.value).toBe('error'); await ctx.manager.load(); expect(ctx.manager.items.value).toHaveLength(1); ctx.wrapper.unmount()
  })
  it('只读用户可复制引用但不能新增/删除', async () => {
    const ctx = harness(); ctx.canManage.value = false; await flushPromises(); await ctx.manager.create(); await ctx.manager.remove(id); await ctx.manager.copyReference(id)
    expect(post).not.toHaveBeenCalled(); expect(confirm).not.toHaveBeenCalled(); expect(clipboard).toHaveBeenCalledWith(row.host_secret_ref); ctx.wrapper.unmount()
  })
  it('输入验证/失败保留草稿，成功仅接受同项目同名元数据并清值', async () => {
    const ctx = harness(); await flushPromises(); ctx.manager.form.value = { name: 'Invalid name', value: 'dummy', description: '' }
    await ctx.manager.create(); expect(post).not.toHaveBeenCalled()
    ctx.manager.form.value = { name: row.name, value: 'dummy', description: row.description }; post.mockRejectedValueOnce(new Error('Offline')); await ctx.manager.create()
    expect(ctx.manager.form.value.value).toBe('dummy'); expect(ctx.manager.writeError.value).toBe(true)
    post.mockResolvedValueOnce({ ...row, name: 'OTHER' }); await ctx.manager.create(); expect(success).not.toHaveBeenCalled()
    post.mockResolvedValueOnce(row); await ctx.manager.create(); expect(ctx.manager.form.value.value).toBe(''); expect(success).toHaveBeenCalledTimes(1); expect(ctx.manager.items.value).toHaveLength(1); ctx.wrapper.unmount()
  })
  it('删除取消无POST，确认后响应资源必须匹配', async () => {
    const ctx = harness(); await flushPromises(); confirm.mockResolvedValueOnce(false); await ctx.manager.remove(id); expect(post).not.toHaveBeenCalled()
    post.mockResolvedValueOnce({ deleted: true, secret_id: 'f0050000-0000-4000-8000-000000000099' }); await ctx.manager.remove(id); expect(ctx.manager.items.value).toHaveLength(1)
    post.mockResolvedValueOnce({ deleted: false, secret_id: id }); await ctx.manager.remove(id); expect(ctx.manager.items.value).toEqual([]); ctx.wrapper.unmount()
  })
  it('确认期间重复点击去重，撤权清值且不发旧删除', async () => {
    let resolve!: (value: boolean) => void; confirm.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); ctx.manager.form.value.value = 'dummy'; const task = ctx.manager.remove(id); await ctx.manager.remove(id)
    expect(confirm).toHaveBeenCalledTimes(1); ctx.canManage.value = false; expect(ctx.manager.form.value.value).toBe(''); resolve(true); await task; expect(post).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
  it('项目/权限ABA及卸载取消GET并忽略迟到元数据', async () => {
    const pending: Array<(value: unknown) => void> = []; get.mockImplementation(() => new Promise(resolve => pending.push(resolve)))
    const ctx = harness(), signal = get.mock.calls[0]![1].signal as AbortSignal; ctx.manager.form.value.value = 'dummy'
    ctx.projectId.value = 'other'; ctx.projectId.value = project; ctx.ready.value = false; ctx.ready.value = true
    expect(signal.aborted).toBe(true); expect(ctx.manager.form.value.value).toBe(''); pending[0]!({ list: [row] }); await flushPromises(); expect(ctx.manager.items.value).toEqual([])
    const lastSignal = get.mock.calls[3]![1].signal as AbortSignal; ctx.wrapper.unmount(); expect(lastSignal.aborted).toBe(true); pending[3]!({ list: [row] }); await flushPromises(); expect(ctx.manager.items.value).toEqual([])
  })
  it('在途写离页重入维持锁/清值，旧响应无迟到通知，结束后补读', async () => {
    let resolve!: (value: unknown) => void; post.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const ctx = harness(); await flushPromises(); ctx.manager.form.value = { name: row.name, value: 'dummy', description: '' }; const task = ctx.manager.create()
    ctx.active.value = false; ctx.active.value = true; expect(ctx.manager.form.value.value).toBe(''); expect((post.mock.calls[0]![2].signal as AbortSignal).aborted).toBe(false)
    await ctx.manager.create(); expect(post).toHaveBeenCalledTimes(1); resolve(row); await task; await flushPromises(); expect(get).toHaveBeenCalledTimes(2); expect(success).not.toHaveBeenCalled(); ctx.wrapper.unmount()
  })
})
