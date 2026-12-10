import { createApp } from 'vue'
import { describe, expect, it } from 'vitest'
import { useGpuInventoryPresentation } from '../../../../frontend/composables/useGpuInventoryPresentation'

describe('GPU memory presentation', () => {
  it('preserves fractional memory instead of rounding available capacity upward', () => {
    // composable 内部 inject('pluginSDK')，必须在真实应用上下文里执行；
    // effectScope 只提供「作用域」不提供 app 上下文，Vue 会报
    // inject() can only be used inside setup()。
    const presentation = createApp({}).runWithContext(() => useGpuInventoryPresentation())
    expect(presentation.formatMemory(7.5)).toBe('7.5 GB')
    expect(presentation.formatMemory(16)).toBe('16 GB')
    expect(presentation.formatHeartbeat(null)).toBe('心跳时间未知')
    expect(presentation.formatHeartbeat('invalid-internal-value')).toBe('心跳时间未知')
    for (const value of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
      expect(presentation.formatMemory(value)).toBe('显存未知')
    }
  })
})
