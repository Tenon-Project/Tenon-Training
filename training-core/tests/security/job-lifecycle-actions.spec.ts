import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useJobLifecycleActions, type JobLifecycleSource } from '../../frontend/composables/useJobLifecycleActions.ts'
import zhCN from '../../frontend/i18n/zh-CN.json'

const sourceId = '11111111-1111-4111-8111-111111111111'
const projectId = '22222222-2222-4222-8222-222222222222'
const experimentId = '33333333-3333-4333-8333-333333333333'
const childId = '44444444-4444-4444-8444-444444444444'

function setup(state = 'failed') {
  const gpu = { kind: 'gpu', count: 2, vendor: 'nvidia', min_memory_gb: 16, architecture: 'inventory-only' }
  const job = ref<JobLifecycleSource | null>({ id: sourceId, project_id: projectId, experiment_id: experimentId,
    state, entrypoint: 'train.py', priority: 0, max_runtime_seconds: 0, gpu_request: gpu })
  const canRead = ref(true), canSubmit = ref(true), canCancel = ref(true), canResume = ref(true)
  const canReadCheckpoints = ref(true)
  const checkpointIds = ref(['checkpoint-1'])
  const post = vi.fn(), get = vi.fn(), notify = vi.fn(), reload = vi.fn(async () => undefined), navigate = vi.fn(async () => undefined)
  let actions!: ReturnType<typeof useJobLifecycleActions>
  const wrapper = mount(defineComponent({ setup() {
    actions = useJobLifecycleActions({ job, canRead, canSubmit, canCancel, canResume, canReadCheckpoints, checkpointIds, reload, navigate })
    return () => h('div')
  } }), { global: { provide: {
    httpClient: { post, get }, pluginFrontendHost: { notify },
    pluginSDK: { i18n: (key: string) => {
      const value = key.split('.').reduce<unknown>((parent, part) => parent && typeof parent === 'object'
        ? (parent as Record<string, unknown>)[part] : undefined, zhCN)
      return typeof value === 'string' ? value : key
    } },
  } } })
  get.mockResolvedValue({ id: childId, project_id: projectId, experiment_id: experimentId, derived_from_job_id: sourceId, lineage_kind: 'retry' })
  return { actions, wrapper, job, canRead, canSubmit, canCancel, canResume, canReadCheckpoints, checkpointIds, post, get, notify, reload, navigate }
}

describe('job lifecycle operations', () => {
  it.each(['pending_approval', 'blocked_no_runner', 'pending_approval_unavailable'])('supports the existing nonterminal state %s', state => {
    const s = setup(state)
    expect(s.actions.canStop.value).toBe(true)
    expect(s.actions.canRetry.value).toBe(false)
    expect(s.actions.canArchive.value).toBe(false)
    s.wrapper.unmount()
  })

  it('invalidates a selected checkpoint confirmation when read permission is revoked and restored', async () => {
    const s = setup()
    s.actions.openCloneDialog()
    s.actions.cloneForm.value.resumeCheckpointId = 'checkpoint-1'
    s.canReadCheckpoints.value = false; s.canReadCheckpoints.value = true
    await s.actions.onClone()
    expect(s.post).not.toHaveBeenCalled()
    expect(s.actions.cloneDialog.value).toBe(false)
    s.wrapper.unmount()
  })

  it.each(['post', 'detail'])('invalidates a checkpoint clone during %s after read permission is revoked and restored', async phase => {
    const s = setup()
    s.actions.openCloneDialog()
    s.actions.cloneForm.value.resumeCheckpointId = 'checkpoint-1'
    let finish: (value: unknown) => void = () => undefined
    s.post.mockResolvedValue({ job_id: childId, state: 'queued' })
    s.get.mockResolvedValue({ id: childId, project_id: projectId, experiment_id: experimentId, derived_from_job_id: sourceId, lineage_kind: 'clone' })
    const request = () => new Promise(resolve => { finish = resolve })
    if (phase === 'post') s.post.mockImplementation(request)
    else s.get.mockImplementation(request)
    const pending = s.actions.onClone()
    await flushPromises()
    s.canReadCheckpoints.value = false; s.canReadCheckpoints.value = true
    finish(phase === 'post' ? { job_id: childId, state: 'queued' }
      : { id: childId, project_id: projectId, experiment_id: experimentId, derived_from_job_id: sourceId, lineage_kind: 'clone' })
    await pending
    expect(s.notify).not.toHaveBeenCalled()
    expect(s.navigate).not.toHaveBeenCalled()
    s.wrapper.unmount()
  })

  it('does not confuse a transient checkpoint reload with permission revocation', async () => {
    const s = setup()
    s.actions.openCloneDialog()
    s.actions.cloneForm.value.resumeCheckpointId = 'checkpoint-1'
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    s.get.mockResolvedValue({ id: childId, project_id: projectId, experiment_id: experimentId, derived_from_job_id: sourceId, lineage_kind: 'clone' })
    const pending = s.actions.onClone()
    s.canResume.value = false; s.canResume.value = true
    finish({ job_id: childId, state: 'queued' })
    await pending
    expect(s.navigate).toHaveBeenCalledTimes(1)
    s.wrapper.unmount()
  })

  it('requires explicit stop confirmation and deduplicates in-flight requests', async () => {
    const s = setup('running')
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    await s.actions.onCancel()
    expect(s.post).not.toHaveBeenCalled()
    s.actions.requestStop()
    const pending = s.actions.onCancel()
    await s.actions.onCancel()
    expect(s.post).toHaveBeenCalledTimes(1)
    finish({ ...s.job.value })
    await pending
    expect(s.actions.stopDialog.value).toBe(false)
    expect(s.notify).toHaveBeenCalledWith('已发送停止请求', 'success')
    expect(s.reload).toHaveBeenCalledTimes(1)
    s.wrapper.unmount()
  })

  it('rejects wrong-scope or missing operation responses without false success', async () => {
    const s = setup('running')
    s.actions.requestStop()
    s.post.mockResolvedValue(null)
    await s.actions.onCancel()
    expect(s.actions.stopDialog.value).toBe(true)
    expect(s.notify).toHaveBeenLastCalledWith('停止请求失败，请重试', 'error')
    expect(s.reload).not.toHaveBeenCalled()
    s.job.value = { ...s.job.value!, state: 'failed' }
    s.actions.requestArchive()
    s.post.mockResolvedValue({ ...s.job.value, project_id: 'foreign', archived_at: new Date().toISOString() })
    await s.actions.onArchive()
    expect(s.navigate).not.toHaveBeenCalled()
    expect(s.notify).toHaveBeenLastCalledWith('归档操作失败，请重试', 'error')
    s.wrapper.unmount()
  })

  it('invalidates an open confirmation and pending result after permission revocation and restoration', async () => {
    const s = setup('running')
    s.actions.requestStop()
    s.canCancel.value = false; s.canCancel.value = true
    await s.actions.onCancel()
    expect(s.post).not.toHaveBeenCalled()
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    s.actions.requestStop()
    const pending = s.actions.onCancel()
    s.canCancel.value = false; s.canCancel.value = true
    finish({ ...s.job.value })
    await pending
    expect(s.notify).not.toHaveBeenCalled()
    expect(s.reload).not.toHaveBeenCalled()
    expect(s.actions.busy.value).toBe(false)
    s.wrapper.unmount()
  })

  it('does not archive an active job or navigate after resource replacement or unmount', async () => {
    const s = setup('running')
    s.actions.requestArchive()
    await s.actions.onArchive()
    expect(s.post).not.toHaveBeenCalled()
    s.job.value = { ...s.job.value!, state: 'completed' }
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    s.actions.requestArchive()
    const original = { ...s.job.value!, archived_at: new Date().toISOString() }
    const pending = s.actions.onArchive()
    s.job.value = { ...s.job.value!, id: childId }
    finish(original)
    await pending
    expect(s.navigate).not.toHaveBeenCalled()
    s.actions.requestArchive()
    const unmounting = s.actions.onArchive()
    s.wrapper.unmount()
    finish({ ...s.job.value, archived_at: new Date().toISOString() })
    await unmounting
    expect(s.navigate).not.toHaveBeenCalled()
  })

  it('reuses the retry key after an uncertain failure and validates child scope before navigation', async () => {
    const s = setup()
    s.post.mockRejectedValueOnce(new Error('connection lost')).mockResolvedValue({ job_id: childId, state: 'queued' })
    await s.actions.onRetry()
    expect(s.notify).toHaveBeenLastCalledWith('无法确认重试结果，请重试', 'error')
    await s.actions.onRetry()
    expect(s.post.mock.calls[0]?.[1]).toEqual(s.post.mock.calls[1]?.[1])
    expect(s.navigate).toHaveBeenCalledWith(`/plugins/training-core/jobs/${childId}`)
    s.get.mockResolvedValue({ id: childId, project_id: 'foreign', experiment_id: experimentId, derived_from_job_id: sourceId, lineage_kind: 'retry' })
    await s.actions.onRetry()
    expect(s.navigate).toHaveBeenCalledTimes(1)
    expect(s.notify).toHaveBeenLastCalledWith('无法确认重试结果，请重试', 'error')
    s.wrapper.unmount()
  })

  it('does not fetch or navigate for malformed or late resubmission replies', async () => {
    const s = setup()
    for (const reply of [null, {}, { job_id: '../other', state: 'queued' }, { job_id: sourceId, state: 'queued' }, { job_id: childId, state: 'unknown' }]) {
      s.post.mockResolvedValue(reply)
      await s.actions.onRetry()
    }
    expect(s.get).not.toHaveBeenCalled()
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const pending = s.actions.onRetry()
    s.job.value = { ...s.job.value!, id: childId }
    finish({ job_id: childId, state: 'queued' })
    await pending
    expect(s.get).not.toHaveBeenCalled()
    expect(s.navigate).not.toHaveBeenCalled()
    s.wrapper.unmount()
  })

  it('validates clone fields and only sends current readable checkpoint and supported GPU constraints', async () => {
    const s = setup()
    s.actions.openCloneDialog()
    expect(s.actions.cloneForm.value.maxRuntimeSeconds).toBe(0)
    s.actions.cloneForm.value = { entrypoint: '', gpuCount: 0, priority: 1001, maxRuntimeSeconds: '', resumeCheckpointId: 'foreign' }
    await s.actions.onClone()
    expect(Object.keys(s.actions.cloneErrors.value)).toHaveLength(5)
    expect(s.post).not.toHaveBeenCalled()
    s.actions.cloneForm.value = { entrypoint: 'new.py', gpuCount: 2, priority: -10, maxRuntimeSeconds: 0, resumeCheckpointId: 'checkpoint-1' }
    s.canResume.value = false
    await s.actions.onClone()
    expect(s.post).not.toHaveBeenCalled()
    s.canResume.value = true
    s.post.mockResolvedValue({ job_id: childId, state: 'queued' })
    s.get.mockResolvedValue({ id: childId, project_id: projectId, experiment_id: experimentId, derived_from_job_id: sourceId, lineage_kind: 'clone' })
    await s.actions.onClone()
    const payload = s.post.mock.calls[0]?.[1]
    expect(payload.gpu_request).toEqual({ kind: 'gpu', count: 2, vendor: 'nvidia', min_memory_gb: 16, mig_profile: '' })
    expect(payload.resume_checkpoint_id).toBe('checkpoint-1')
    expect(s.actions.cloneDialog.value).toBe(false)
    s.wrapper.unmount()
  })

  it('preserves failed clone input, reuses keys per normalized payload, and deduplicates clicks', async () => {
    const s = setup()
    s.actions.openCloneDialog()
    s.actions.cloneForm.value.entrypoint = 'changed.py'
    s.post.mockRejectedValue(new Error('connection lost'))
    await s.actions.onClone()
    expect(s.actions.cloneForm.value.entrypoint).toBe('changed.py')
    expect(s.actions.cloneDialog.value).toBe(true)
    await s.actions.onClone()
    expect(s.post.mock.calls[0]?.[1]).toEqual(s.post.mock.calls[1]?.[1])
    s.actions.cloneForm.value.gpuCount = 3
    await s.actions.onClone()
    expect(s.post.mock.calls[2]?.[1].idempotency_key).not.toBe(s.post.mock.calls[0]?.[1].idempotency_key)
    s.actions.cloneForm.value.gpuCount = 2
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const pending = s.actions.onClone()
    await s.actions.onClone()
    expect(s.post).toHaveBeenCalledTimes(4)
    expect(s.post.mock.calls[3]?.[1]).toEqual(s.post.mock.calls[0]?.[1])
    finish(null)
    await pending
    expect(s.actions.busy.value).toBe(false)
    s.wrapper.unmount()
  })

  it('keeps a completed operation successful when navigation fails', async () => {
    const s = setup()
    s.actions.requestArchive()
    s.post.mockResolvedValue({ ...s.job.value, archived_at: new Date().toISOString() })
    s.navigate.mockRejectedValue(new Error('navigation failed'))
    await s.actions.onArchive()
    expect(s.notify).toHaveBeenCalledWith('任务已从实验默认列表移除', 'success')
    expect(s.notify).toHaveBeenLastCalledWith('操作已完成，但无法打开目标页面', 'error')
    expect(s.notify).not.toHaveBeenCalledWith('归档操作失败，请重试', 'error')
    s.wrapper.unmount()
  })
})
