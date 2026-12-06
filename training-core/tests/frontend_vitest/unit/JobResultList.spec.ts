import { describe, expect, it } from 'vitest'
import { useJobResultList } from '../../../frontend/composables/useJobResultList.ts'

describe('job result lists', () => {
  it.each([undefined, 429, 500, 503])('网络与服务错误保留最近成功数据 %s', async status => {
    const state = useJobResultList<{ id: string }>()
    await state.load(async () => ({ list: [{ id: 'known' }] }))
    await state.load(async () => { throw status === undefined ? new Error('offline') : { response: { status } } })
    expect(state.items.value).toEqual([{ id: 'known' }])
    expect(state.loadError.value).toBe(true)
    expect(state.accessError.value).toBe(null)
  })

  it.each([401, 403, 404])('不在服务端访问拒绝后保留旧结果 %s', async status => {
    const state = useJobResultList<{ id: string }>()
    await state.load(async () => ({ list: [{ id: 'previous-private-result' }] }))
    await state.load(async () => { throw { response: { status } } })
    expect(state.items.value).toEqual([])
    expect(state.loadError.value).toBe(true)
    expect(state.accessError.value).toBe(status === 404 ? 'missing' : 'denied')
    await state.load(async () => ({ list: [{ id: 'newly-authorized-result' }] }))
    expect(state.accessError.value).toBe(null)
    expect(state.loadError.value).toBe(false)
    expect(state.items.value).toEqual([{ id: 'newly-authorized-result' }])
  })

  it('忽略旧读取的访问拒绝，不清除更新会话的结果', async () => {
    const state = useJobResultList<{ id: string }>()
    let rejectOld!: (error: unknown) => void
    const old = state.load(() => new Promise((_, reject) => { rejectOld = reject }))
    await state.load(async () => ({ list: [{ id: 'current' }] }))
    rejectOld({ response: { status: 403 } })
    await old
    expect(state.items.value).toEqual([{ id: 'current' }])
    expect(state.accessError.value).toBe(null)
    expect(state.loadError.value).toBe(false)
    await state.load(async () => { throw { response: { status: 404 } } })
    state.reset()
    expect(state.accessError.value).toBe(null)
    expect(state.loadError.value).toBe(false)
  })

  it('distinguishes a successful empty list from a failed read and preserves known rows', async () => {
    const state = useJobResultList<{ id: string }>()

    await state.load(async () => ({ list: [] }))
    expect(state.items.value).toEqual([])
    expect(state.loadError.value).toBe(false)

    await state.load(async () => ({ list: [{ id: 'artifact-1' }] }))
    await state.load(async () => null)
    expect(state.items.value).toEqual([{ id: 'artifact-1' }])
    expect(state.loadError.value).toBe(true)

    await state.load(async () => ({ list: [] }))
    expect(state.items.value).toEqual([])
    expect(state.loadError.value).toBe(false)
  })

  it('isolates a failed section and ignores a response from an older request', async () => {
    const artifacts = useJobResultList<{ id: string }>()
    const checkpoints = useJobResultList<{ id: string }>()
    await Promise.all([
      artifacts.load(async () => { throw new Error('service unavailable') }),
      checkpoints.load(async () => ({ list: [{ id: 'checkpoint-1' }] })),
    ])
    expect(artifacts.loadError.value).toBe(true)
    expect(checkpoints.items.value).toEqual([{ id: 'checkpoint-1' }])
    expect(checkpoints.loadError.value).toBe(false)

    let finishOld: (value: { list: { id: string }[] }) => void = () => undefined
    const oldRead = checkpoints.load(() => new Promise(resolve => { finishOld = resolve }))
    await checkpoints.load(async () => ({ list: [{ id: 'checkpoint-2' }] }))
    finishOld({ list: [{ id: 'stale' }] })
    await oldRead
    expect(checkpoints.items.value).toEqual([{ id: 'checkpoint-2' }])
  })

  it('does not publish aborted or reset responses into a different task', async () => {
    const state = useJobResultList<{ id: string }>()
    await state.load(async () => ({ list: [{ id: 'known' }] }))
    const controller = new AbortController()
    let finish: (value: { list: { id: string }[] }) => void = () => undefined
    const aborted = state.load(() => new Promise(resolve => { finish = resolve }), controller.signal)
    controller.abort()
    finish({ list: [{ id: 'aborted' }] })
    await aborted
    expect(state.items.value).toEqual([{ id: 'known' }])
    expect(state.loadError.value).toBe(false)

    const oldTask = state.load(() => new Promise(resolve => { finish = resolve }))
    state.reset()
    finish({ list: [{ id: 'old-task' }] })
    await oldTask
    expect(state.items.value).toEqual([])
    expect(state.loading.value).toBe(false)
  })
})
