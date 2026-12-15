import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useExperimentJobArchive, type ExperimentArchiveJob } from '../../frontend/composables/useExperimentJobArchive.ts'

const job: ExperimentArchiveJob = { id: 'd0800000-0000-4000-8000-000000000001', experiment_id: 'd0800000-0000-4000-8000-000000000002', project_id: 'd0800000-0000-4000-8000-000000000003', state: 'failed', can_archive: true }
function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (error: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function harness(post = vi.fn().mockResolvedValue({ ...job, archived_at: '2026-10-10T11:00:00Z' })) {
  const experimentId = ref(job.experiment_id), projectId = ref(job.project_id), jobs = ref([{ ...job }]), canSubmit = ref(true), loading = ref(false)
  let generation = 0, operation!: ReturnType<typeof useExperimentJobArchive>
  const notify = vi.fn(), reload = vi.fn(async () => undefined)
  const wrapper = mount(defineComponent({ setup() {
    operation = useExperimentJobArchive({ experimentId, projectId, jobs, canSubmit, loading, generation: () => generation, reload })
    return () => h('div')
  } }), { global: { provide: { httpClient: { post }, pluginFrontendHost: { notify } } } })
  return { operation, wrapper, post, notify, reload, jobs, canSubmit, loading, experimentId, projectId, invalidate: () => generation++ }
}
describe('实验任务归档确认和作用域', () => {
  it('打开原确认、去重提交、保留空payload和成功重读', async () => {
    const request = deferred<unknown>(), ctx = harness(vi.fn().mockReturnValue(request.promise))
    ctx.operation.requestArchive(ctx.jobs.value[0]!)
    expect(ctx.operation.archiveDialog.value).toBe(true)
    const first = ctx.operation.archiveSelectedJob()
    await ctx.operation.archiveSelectedJob()
    expect(ctx.post).toHaveBeenCalledTimes(1)
    expect(ctx.post).toHaveBeenCalledWith(expect.stringContaining(job.id), {}, expect.objectContaining({ suppressErrorToast: true }))
    request.resolve({ ...job, archived_at: '2026-10-10T11:00:00Z' })
    await first
    expect(ctx.operation.archiveDialog.value).toBe(false)
    expect(ctx.reload).toHaveBeenCalledOnce()
    ctx.wrapper.unmount()
  })
  it('取消确认不发请求', async () => {
    const ctx = harness()
    ctx.operation.requestArchive(ctx.jobs.value[0]!)
    ctx.operation.archiveDialog.value = false
    await ctx.operation.archiveSelectedJob()
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.operation.archiveDialog.value).toBe(false)
    ctx.wrapper.unmount()
  })
  it.each(['permission', 'state', 'scope', 'collection', 'generation', 'loading'])('确认后复查%s', async (change) => {
    const ctx = harness()
    ctx.operation.requestArchive(ctx.jobs.value[0]!)
    if (change === 'permission') ctx.canSubmit.value = false
    if (change === 'state') ctx.jobs.value[0]!.state = 'running'
    if (change === 'scope') ctx.experimentId.value = 'd0800000-0000-4000-8000-000000000004'
    if (change === 'collection') ctx.jobs.value = []
    if (change === 'generation') ctx.invalidate()
    if (change === 'loading') ctx.loading.value = true
    await ctx.operation.archiveSelectedJob()
    expect(ctx.post).not.toHaveBeenCalled()
    expect(ctx.operation.archiveDialog.value).toBe(false)
    ctx.wrapper.unmount()
  })
  it('不接受伪造、外项目、未授权或非终态记录', () => {
    const ctx = harness()
    for (const item of [{ ...job }, { ...job, can_archive: false }, { ...job, project_id: 'other' }, { ...job, state: 'running' }]) ctx.operation.requestArchive(item)
    expect(ctx.operation.archiveDialog.value).toBe(false)
    ctx.wrapper.unmount()
  })
  it.each([true, false])('A→B→A迟到%s不通知或重读', async success => {
    const request = deferred<unknown>(), ctx = harness(vi.fn().mockReturnValue(request.promise))
    ctx.operation.requestArchive(ctx.jobs.value[0]!)
    const pending = ctx.operation.archiveSelectedJob()
    await flushPromises()
    ctx.experimentId.value = 'd0800000-0000-4000-8000-000000000004'; ctx.invalidate()
    ctx.experimentId.value = job.experiment_id; ctx.invalidate()
    if (success) request.resolve({ ...job, archived_at: '2026-10-10T11:00:00Z' })
    else request.reject(new Error('private error'))
    await pending
    expect(ctx.notify).not.toHaveBeenCalled()
    expect(ctx.reload).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('失败保留确认可重试，未知或错误资源响应拒绝成功', async () => {
    const ctx = harness(vi.fn().mockResolvedValue({ ...job, project_id: 'foreign', archived_at: 'now' }))
    ctx.operation.requestArchive(ctx.jobs.value[0]!)
    await ctx.operation.archiveSelectedJob()
    expect(ctx.notify).toHaveBeenCalledWith('操作失败，请稍后重试', 'error')
    expect(ctx.operation.archiveDialog.value).toBe(true)
    expect(ctx.operation.archiving.value).toBe(false)
    expect(ctx.reload).not.toHaveBeenCalled()
    ctx.wrapper.unmount()
  })
  it('卸载后不通知或重读', async () => {
    const request = deferred<unknown>(), ctx = harness(vi.fn().mockReturnValue(request.promise))
    ctx.operation.requestArchive(ctx.jobs.value[0]!)
    const pending = ctx.operation.archiveSelectedJob()
    ctx.wrapper.unmount()
    request.resolve({ ...job, archived_at: 'now' }); await pending
    expect(ctx.notify).not.toHaveBeenCalled()
    expect(ctx.reload).not.toHaveBeenCalled()
  })
})
