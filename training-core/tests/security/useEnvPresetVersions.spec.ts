import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useEnvPresetVersions } from '../../frontend/composables/useEnvPresetVersions.ts'
import type { EnvPresetVersionItem } from '../../frontend/types/envPresetVersions.ts'

const project = 'dde1cda7-428b-42fc-94c3-e3d3c2e3b5e9'
const preset = 'f0050000-0000-0000-0000-000000000001'
function row(version = 1): EnvPresetVersionItem { return { id: `version-${version}`, project_id: project, preset_id: preset, version, kind: 'venv', spec_json: {}, wheelhouse: { status: 'ready' } } }
function page(rows: EnvPresetVersionItem[] = [row()], currentPage = 1, maxPage = rows.length ? 1 : 0) { return { list: rows, currentPage, maxPage } }
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
async function harness(get = vi.fn().mockResolvedValue(page()), post = vi.fn().mockResolvedValue({ status: 'pending' }), confirm = vi.fn().mockResolvedValue(true)) {
  const projectId = ref(project), presetId = ref(preset), refreshKey = ref(0)
  const canWrite = ref(true), canDelete = ref(true)
  const changed = vi.fn(), notify = vi.fn()
  let versions!: ReturnType<typeof useEnvPresetVersions>
  const wrapper = mount(defineComponent({ setup() {
    versions = useEnvPresetVersions({ projectId, presetId, refreshKey, canWrite, canDelete, changed })
    return () => h('div')
  } }), { global: { provide: { httpClient: { get, post }, pluginFrontendHost: { confirm, notify } } } })
  await flushPromises()
  return { wrapper, versions, get, post, confirm, changed, notify, projectId, presetId, refreshKey, canWrite, canDelete }
}
describe('不可变环境版本作用域与写操作', () => {
  it('无写权限不发请求或确认', async () => {
    const ctx = await harness()
    ctx.canWrite.value = false
    ctx.canDelete.value = false
    await ctx.versions.onBuildWheelhouse(row())
    await ctx.versions.onDelete(row())
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.confirm).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('追加分页失败保留旧页，重试仍读同一页且保持选择', async () => {
    const rows = Array.from({ length: 20 }, (_, i) => row(i + 1))
    const get = vi.fn().mockResolvedValueOnce(page(rows, 1, 2)).mockRejectedValueOnce(new Error('Offline')).mockResolvedValueOnce(page([row(21)], 2, 2))
    const ctx = await harness(get)
    ctx.versions.selectedVersionId.value = rows[9].id
    await ctx.versions.load(true)
    expect(ctx.versions.versions.value).toHaveLength(20)
    expect(ctx.versions.loadError.value).toBe(true)
    await ctx.versions.load(true)
    expect(ctx.versions.versions.value).toHaveLength(21)
    expect(ctx.versions.selectedVersionId.value).toBe(rows[9].id)
    expect(ctx.versions.hasMore.value).toBe(false)
    expect(get.mock.calls.slice(1).map(call => call[1].params.page)).toEqual([2, 2])
    ctx.wrapper.unmount()
  })
  it.each(['missing-owner', 'foreign-project', 'foreign-preset', 'bad-version', 'bad-spec', 'bad-wheelhouse', 'missing-status', 'null-status', 'duplicate'])('拒绝%s版本响应', async kind => {
    const value: Record<string, unknown> = { ...row() }
    if (kind === 'missing-owner') delete value.project_id
    if (kind === 'foreign-project') value.project_id = 'foreign'
    if (kind === 'foreign-preset') value.preset_id = 'foreign'
    if (kind === 'bad-version') value.version = 'NaN'
    if (kind === 'bad-spec') value.spec_json = []
    if (kind === 'bad-wheelhouse') value.wheelhouse = { status: 'unknown' }
    if (kind === 'missing-status') value.wheelhouse = {}
    if (kind === 'null-status') value.wheelhouse = { status: null }
    const ctx = await harness(vi.fn().mockResolvedValue({ list: kind === 'duplicate' ? [value, value] : [value], currentPage: 1, maxPage: 1 }))
    expect(ctx.versions.loadError.value).toBe(true)
    expect(ctx.versions.versions.value).toEqual([])
    ctx.wrapper.unmount()
  })
  it('预设切换允许新读取，旧成功与旧错误不能覆盖', async () => {
    const old = deferred<ReturnType<typeof page>>()
    const get = vi.fn().mockReturnValueOnce(old.promise).mockResolvedValueOnce(page([{ ...row(), preset_id: 'new-preset' }]))
    const ctx = await harness(get)
    const signal = get.mock.calls[0][1].signal as AbortSignal
    ctx.presetId.value = 'new-preset'
    await flushPromises()
    expect(signal.aborted).toBe(true)
    old.resolve(page())
    await flushPromises()
    expect(ctx.versions.selectedVersion.value?.preset_id).toBe('new-preset')
    expect(ctx.versions.loadError.value).toBe(false)
    ctx.wrapper.unmount()
  })
  it.each(['pending', 'building'])('远端%s构建不能重放force提交', async status => {
    const ctx = await harness(vi.fn().mockResolvedValue(page([{ ...row(), wheelhouse: { status } }])))
    await ctx.versions.onBuildWheelhouse(ctx.versions.versions.value[0])
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('构建本地在途去重，保留原force契约', async () => {
    const result = deferred<{ status: string }>()
    const ctx = await harness(vi.fn().mockResolvedValue(page()), vi.fn().mockReturnValue(result.promise))
    const pending = ctx.versions.onBuildWheelhouse(row())
    await ctx.versions.onBuildWheelhouse(row())
    expect(ctx.post).toHaveBeenCalledTimes(1)
    expect(ctx.post.mock.calls[0][1]).toEqual({ force: true })
    result.resolve({ status: 'pending' })
    await pending
    expect(ctx.versions.buildingId.value).toBe('')
    ctx.wrapper.unmount()
  })
  it('删除确认前锁重复事件，取消释放锁且不写入', async () => {
    const decision = deferred<boolean>()
    const ctx = await harness(vi.fn().mockResolvedValue(page()), vi.fn(), vi.fn().mockReturnValue(decision.promise))
    const pending = ctx.versions.onDelete(row())
    await ctx.versions.onDelete(row())
    expect(ctx.confirm).toHaveBeenCalledTimes(1)
    decision.resolve(false)
    await pending
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.versions.deletingId.value).toBe('')
    ctx.wrapper.unmount()
  })
  it.each(['permission', 'scope', 'aba', 'unmount'])('确认期间%s变化拒绝删除', async kind => {
    const decision = deferred<boolean>()
    const ctx = await harness(vi.fn().mockResolvedValue(page()), vi.fn(), vi.fn().mockReturnValue(decision.promise))
    const pending = ctx.versions.onDelete(row())
    if (kind === 'permission') ctx.canDelete.value = false
    if (kind === 'scope') ctx.projectId.value = 'other'
    if (kind === 'aba') { ctx.presetId.value = 'other'; ctx.presetId.value = preset }
    if (kind === 'unmount') ctx.wrapper.unmount()
    decision.resolve(true)
    await pending
    expect(ctx.post).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('删除后的重读期间切换资源，旧changed不得进入新页面', async () => {
    const reload = deferred<ReturnType<typeof page>>()
    const get = vi.fn().mockResolvedValueOnce(page()).mockReturnValueOnce(reload.promise).mockResolvedValue(page())
    const ctx = await harness(get, vi.fn().mockResolvedValue({ deleted: false, version_id: row().id }))
    const pending = ctx.versions.onDelete(row())
    await flushPromises()
    ctx.presetId.value = 'other'
    ctx.presetId.value = preset
    await flushPromises()
    reload.resolve(page())
    await pending
    expect(ctx.changed).not.toHaveBeenCalled()
    expect(ctx.post.mock.calls[0][1]).toEqual({})
    ctx.wrapper.unmount()
  })
  it('迟到构建响应不通知新资源且卸载取消读取', async () => {
    const result = deferred<{ status: string }>()
    const ctx = await harness(vi.fn().mockResolvedValue(page()), vi.fn().mockReturnValue(result.promise))
    const pending = ctx.versions.onBuildWheelhouse(row())
    ctx.presetId.value = 'other'
    result.resolve({ status: 'pending' })
    await pending
    expect(ctx.notify).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
    expect((ctx.get.mock.calls.at(-1)![1].signal as AbortSignal).aborted).toBe(true)
  })
})
