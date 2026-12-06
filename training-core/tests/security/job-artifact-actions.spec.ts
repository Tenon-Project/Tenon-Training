import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useJobArtifactActions } from '../../frontend/composables/useJobArtifactActions.ts'
import { parseJobArtifactDownload } from '../../frontend/composables/jobArtifactParsers.ts'
import { trainingEndpoints } from '../../frontend/composables/trainingEndpoints.ts'
import zhCN from '../../frontend/i18n/zh-CN.json'

const scope = { id: 'artifact-1', jobId: 'job-1', projectId: 'project-1' }
const artifact = { id: scope.id, job_id: scope.jobId, project_id: scope.projectId, deleted: false }
const download = { artifact, download_url: 'https://objects.example.test/checkpoint.pt?signature=abc', expires_seconds: 600 }

function setup() {
  const jobId = ref('job-1'), projectId = ref('project-1')
  const canRead = ref(true), canWrite = ref(true), canDelete = ref(true)
  const post = vi.fn(), confirm = vi.fn(), notify = vi.fn(), reload = vi.fn(async () => undefined)
  let actions!: ReturnType<typeof useJobArtifactActions>
  const wrapper = mount(defineComponent({
    setup() {
      actions = useJobArtifactActions({
        jobId, projectId, canRead, canWrite, canDelete, reload,
        artifacts: ref([{ id: 'artifact-1', name: 'Checkpoint.pt' }]),
        checkpoints: ref([{ id: 'checkpoint-1', artifact: { id: 'artifact-1' } }]),
      })
      return () => h('div')
    },
  }), { global: { provide: {
    httpClient: { post }, pluginFrontendHost: { confirm, notify },
    pluginSDK: { i18n: (key: string, params?: Record<string, string | number>) => {
      const value = key.split('.').reduce<unknown>((parent, key) => parent && typeof parent === 'object'
        ? (parent as Record<string, unknown>)[key] : undefined, zhCN)
      return typeof value === 'string' ? value.replace(/\{(\w+)\}/g, (match, name: string) => String(params?.[name] ?? match)) : key
    } },
  } } })
  return { actions, wrapper, post, confirm, notify, reload, jobId, projectId, canRead, canWrite, canDelete }
}

afterEach(() => vi.restoreAllMocks())

describe('job artifact download contract', () => {
  it('preserves signed URLs and allows the existing local HTTP storage contract', () => {
    expect(parseJobArtifactDownload(download, scope)).toBe(download.download_url)
    expect(parseJobArtifactDownload({ ...download, download_url: 'http://127.0.0.1:9000/object?token=abc' }, scope)).toContain('http:')
  })

  it.each(['javascript:alert(1)', 'data:text/html,example', 'file:///tmp/model', '//objects.example.test/model',
    'https://user:password@objects.example.test/model', 'https://objects.example.test/model#fragment',
    ' https://objects.example.test/model', 'https://objects.example.test/\nmodel'])('rejects invalid download URLs: %s', url => {
    expect(() => parseJobArtifactDownload({ ...download, download_url: url }, scope)).toThrow()
  })

  it.each([null, {}, { ...download, artifact: { ...artifact, id: 'other' } },
    { ...download, artifact: { ...artifact, project_id: 'other' } },
    { ...download, artifact: { ...artifact, job_id: 'other' } },
    { ...download, artifact: { ...artifact, deleted: true } },
    { ...download, expires_seconds: 0 }, { ...download, expires_seconds: 3601 },
    { ...download, expires_seconds: '600' }])('rejects invalid metadata or resource scope', response => {
    expect(() => parseJobArtifactDownload(response, scope)).toThrow()
  })
})

describe('job artifact operations', () => {
  it('requires delete confirmation, prevents duplicate prompts and rechecks permission after confirmation', async () => {
    const s = setup()
    let finish: (confirmed: boolean) => void = () => undefined
    s.confirm.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const first = s.actions.onDeleteArtifact('artifact-1')
    await s.actions.onDeleteArtifact('artifact-1')
    expect(s.confirm).toHaveBeenCalledTimes(1)
    expect(s.confirm.mock.calls[0]?.[1]).toContain('Checkpoint.pt')
    s.canDelete.value = false
    s.canDelete.value = true
    finish(true)
    await first
    expect(s.post).not.toHaveBeenCalled()
    s.confirm.mockResolvedValue(false)
    await s.actions.onDeleteArtifact('artifact-1')
    expect(s.post).not.toHaveBeenCalled()
    expect(s.actions.busy.value).toBe(false)
    s.wrapper.unmount()
  })

  it('does not execute confirmation from an earlier visit to the same resource', async () => {
    const s = setup()
    let finish: (confirmed: boolean) => void = () => undefined
    s.confirm.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const pending = s.actions.onDeleteArtifact('artifact-1')
    s.jobId.value = 'job-2'
    s.jobId.value = 'job-1'
    finish(true)
    await pending
    expect(s.post).not.toHaveBeenCalled()
    expect(s.actions.busy.value).toBe(false)
    s.wrapper.unmount()
  })

  it('only reports deletion after a matching deleted response and reloads the current results', async () => {
    const s = setup()
    s.confirm.mockResolvedValue(true)
    s.post.mockResolvedValue({ ...artifact, deleted: true })
    await s.actions.onDeleteArtifact('artifact-1')
    expect(s.post.mock.calls[0]?.[0]).toBe(trainingEndpoints.artifacts.delete('artifact-1'))
    expect(s.notify).toHaveBeenCalledWith('已删除产出物', 'success')
    expect(s.reload).toHaveBeenCalledTimes(1)
    s.post.mockResolvedValue({ ...artifact, deleted: false })
    await s.actions.onDeleteArtifact('artifact-1')
    expect(s.notify).toHaveBeenLastCalledWith('删除产出物失败，请重试', 'error')
    expect(s.reload).toHaveBeenCalledTimes(1)
    s.wrapper.unmount()
  })

  it('checks read and write permissions and refuses IDs absent from the current results', async () => {
    const s = setup()
    s.canRead.value = false; s.canWrite.value = false; s.canDelete.value = false
    await s.actions.onDownloadArtifact('artifact-1')
    await s.actions.onMarkCheckpoint('checkpoint-1', 'best')
    await s.actions.onDeleteArtifact('artifact-1')
    s.canRead.value = true; s.canWrite.value = true; s.canDelete.value = true
    await s.actions.onDownloadArtifact('foreign')
    await s.actions.onMarkCheckpoint('foreign', 'latest')
    await s.actions.onDeleteArtifact('foreign')
    expect(s.post).not.toHaveBeenCalled()
    expect(s.confirm).not.toHaveBeenCalled()
    s.wrapper.unmount()
  })

  it('opens only a verified current download and does not notify or navigate on late results', async () => {
    const s = setup()
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    s.post.mockResolvedValue(download)
    await s.actions.onDownloadArtifact('artifact-1')
    expect(open).toHaveBeenCalledWith(download.download_url, '_blank', 'noopener,noreferrer')
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const pending = s.actions.onDownloadArtifact('artifact-1')
    await s.actions.onDownloadArtifact('artifact-1')
    expect(s.post).toHaveBeenCalledTimes(2)
    s.jobId.value = 'job-2'
    finish(download)
    await pending
    expect(open).toHaveBeenCalledTimes(1)
    expect(s.notify).not.toHaveBeenCalled()
    s.wrapper.unmount()
  })

  it('handles invalid download responses, service failures, and permission loss without false success', async () => {
    const s = setup()
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    s.post.mockResolvedValue({ ...download, download_url: 'javascript:alert(1)' })
    await s.actions.onDownloadArtifact('artifact-1')
    expect(open).not.toHaveBeenCalled()
    expect(s.notify).toHaveBeenLastCalledWith('无法下载产出物，请重试', 'error')
    s.post.mockRejectedValue(new Error('service unavailable'))
    await s.actions.onMarkCheckpoint('checkpoint-1', 'latest')
    expect(s.notify).toHaveBeenLastCalledWith('Checkpoint 标记失败，请重试', 'error')
    expect(s.actions.busy.value).toBe(false)
    expect(s.reload).not.toHaveBeenCalled()
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const pending = s.actions.onDownloadArtifact('artifact-1')
    s.canRead.value = false
    s.canRead.value = true
    finish(download)
    await pending
    expect(open).not.toHaveBeenCalled()
    expect(s.actions.busy.value).toBe(false)
    s.wrapper.unmount()
  })

  it('checks checkpoint scope and mark value and suppresses effects after unmount', async () => {
    const s = setup()
    const checkpoint = { id: 'checkpoint-1', job_id: 'job-1', project_id: 'project-1', is_best: true }
    s.post.mockResolvedValue(checkpoint)
    await s.actions.onMarkCheckpoint('checkpoint-1', 'best')
    expect(s.notify).toHaveBeenCalledWith('已标记为最佳 Checkpoint', 'success')
    expect(s.reload).toHaveBeenCalledTimes(1)
    s.post.mockResolvedValue({ ...checkpoint, project_id: 'foreign' })
    await s.actions.onMarkCheckpoint('checkpoint-1', 'best')
    expect(s.reload).toHaveBeenCalledTimes(1)
    let finish: (value: unknown) => void = () => undefined
    s.post.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    const pending = s.actions.onMarkCheckpoint('checkpoint-1', 'latest')
    s.wrapper.unmount()
    finish({ ...checkpoint, is_latest: true })
    await pending
    await flushPromises()
    expect(s.reload).toHaveBeenCalledTimes(1)
    expect(s.actions.busy.value).toBe(false)
  })
})
