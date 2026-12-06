import { describe, expect, it } from 'vitest'
import { workspacePolicyFailureKey } from '../../frontend/composables/workspacePolicyFeedback.ts'

describe('策略写失败产品反馈', () => {
  it.each([
    [409, 'conflict'], [403, 'forbidden'], [404, 'notFound'], [500, 'saveFailed'],
  ])('HTTP%s只映射产品键，不返回原始服务消息', (status, key) => {
    expect(workspacePolicyFailureKey({ response: { status, data: { message: 'secret=private-host-path' } } }))
      .toBe('training_workspace.policy.errors.' + key)
  })

  it('网络错误使用可重试键', () => {
    expect(workspacePolicyFailureKey(new Error('Network Error')))
      .toBe('training_workspace.policy.errors.saveFailed')
  })
})
