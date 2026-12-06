import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { describe, expect, it, vi } from 'vitest'

import {
  trainingApiErrorMessage,
  trainingApiErrorStatus,
  unwrapTrainingApiPayload,
  useTrainingApi,
} from '../../../frontend/composables/useTrainingApi'

interface ProjectDetail {
  id: string
  name: string
}

describe('training-core API composable', () => {
  it('unwraps training-core success envelopes', () => {
    expect(unwrapTrainingApiPayload({
      status: 1,
      data: { id: 'project-1', name: 'demo-project' },
    })).toEqual({ id: 'project-1', name: 'demo-project' })
  })

  it('returns detail payload fields from apiCall', async () => {
    const httpClient = {
      get: vi.fn().mockResolvedValue({
        status: 1,
        data: { id: 'project-1', name: 'demo-project' },
      }),
    }
    const notify = vi.fn()
    let detail: ProjectDetail | null = null

    const Host = defineComponent({
      setup() {
        const { apiCall } = useTrainingApi()
        apiCall<ProjectDetail>(client => client.get('/api/plugins/training-core/projects/project-1'))
          .then(result => { detail = result })
        return () => h('div')
      },
    })

    mount(Host, {
      global: {
        provide: {
          httpClient,
          pluginFrontendHost: { notify },
        },
      },
    })
    await flushPromises()

    expect(detail).toEqual({ id: 'project-1', name: 'demo-project' })
    expect(detail?.name).toBe('demo-project')
    expect(notify).not.toHaveBeenCalled()
  })

  it('delegates permission checks to the host boundary', () => {
    const hasPermission = vi.fn((permission: string | string[]) => permission === 'plugin.training-core.project.read')
    let allowed = false
    let denied = true

    const Host = defineComponent({
      setup() {
        const trainingApi = useTrainingApi()
        allowed = trainingApi.hasPermission('plugin.training-core.project.read')
        denied = trainingApi.hasPermission('plugin.training-core.project.admin')
        return () => h('div')
      },
    })

    mount(Host, {
      global: {
        provide: {
          pluginFrontendHost: { hasPermission },
        },
      },
    })

    expect(allowed).toBe(true)
    expect(denied).toBe(false)
    expect(hasPermission).toHaveBeenCalledTimes(2)
  })

  it('uses the host modal confirmation and fails closed on dismissal or errors', async () => {
    const confirm = vi.fn()
      .mockResolvedValueOnce(true)
      .mockResolvedValueOnce(false)
      .mockRejectedValueOnce(new Error('dialog unavailable'))
    const results: boolean[] = []

    const Host = defineComponent({
      setup() {
        const trainingApi = useTrainingApi()
        void Promise.all([
          trainingApi.confirm('确认操作', '删除资源？'),
          trainingApi.confirm('确认操作', '取消任务？'),
          trainingApi.confirm('确认操作', '停止会话？'),
        ]).then(values => { results.push(...values) })
        return () => h('div')
      },
    })

    mount(Host, {
      global: { provide: { pluginFrontendHost: { confirm } } },
    })
    await flushPromises()

    expect(results).toEqual([true, false, false])
    expect(confirm).toHaveBeenNthCalledWith(1, '确认操作', '删除资源？', 'warning')
  })

  it('extracts HTTP status without depending on an HTTP client implementation', () => {
    expect(trainingApiErrorStatus({ response: { status: 403 } })).toBe(403)
    expect(trainingApiErrorStatus({ response: { status: '404' } })).toBe(404)
    expect(trainingApiErrorStatus(new Error('offline'))).toBeNull()
  })

  it('does not expose generic transport errors through the host notification', async () => {
    const notify = vi.fn()
    const Host = defineComponent({
      setup() {
        const { apiCall } = useTrainingApi()
        void apiCall(client => client.get('/training/projects'))
          .catch(() => undefined)
        return () => h('div')
      },
    })

    mount(Host, {
      global: {
        provide: {
          httpClient: {
            get: vi.fn().mockRejectedValue({
              message: 'Request failed with status code 502',
              response: { data: { message: 'Request failed with status code 502' } },
            }),
          },
          pluginFrontendHost: { notify },
          pluginSDK: { i18n: (key: string) => key === 'training_core.common.errors.unknown' ? '未知错误' : key },
        },
      },
    })
    await flushPromises()

    expect(notify).toHaveBeenCalledWith('未知错误', 'error')
    expect(notify).not.toHaveBeenCalledWith('Request failed with status code 502', 'error')
  })

  it('uses a safe fallback for generic transport errors in page-level messages', () => {
    expect(trainingApiErrorMessage({
      message: 'Network Error',
      response: { data: { message: 'Request failed with status code 502' } },
    }, '操作失败，请重试')).toBe('操作失败，请重试')
    expect(trainingApiErrorMessage({
      response: { data: { message: '字段校验失败' } },
    }, '操作失败，请重试')).toBe('字段校验失败')
  })

  it('reads structured API message fallback without coercing objects', () => {
    expect(trainingApiErrorMessage({ response: { data: { message: {
      key: 'training.dataset.upload_failed', params: { detail: 'fixture' }, fallback: '上传失败，请重试',
    } } } }, '操作失败')).toBe('上传失败，请重试')
    expect(trainingApiErrorMessage({ response: { data: { message: { token: 'must-not-expose' } } } }, '操作失败')).toBe('操作失败')
    expect(trainingApiErrorMessage(new Error('[object Object]'), '操作失败')).toBe('操作失败')
    expect(trainingApiErrorMessage(new Error('HTTP 502: <xml>internal diagnostic</xml>'), '上传失败，请重试')).toBe('上传失败，请重试')
    expect(trainingApiErrorMessage({ response: { data: { message: {
      key: 'api.plugin.operationFailed', fallback: 'PluginExecutionError: private internal diagnostics',
    } } } }, '上传失败，请重试')).toBe('上传失败，请重试')
  })
})
