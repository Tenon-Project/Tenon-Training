import { defineComponent, h } from 'vue'
import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { useProjectWriteUncertainty } from '../../frontend/composables/useProjectWriteUncertainty.ts'
import { createPluginSDK } from '@/shared/plugin-sdk'

function harness(area: 'notifications' | 'resources' | 'webhooks' | 'secrets', storage?: { get<T>(key: string): T | undefined; set(key: string, value: unknown): void }) {
  let marker!: ReturnType<typeof useProjectWriteUncertainty>
  const wrapper = mount(defineComponent({ setup() { marker = useProjectWriteUncertainty(area); return () => h('div') } }), { global: { provide: { pluginSDK: storage ? { storage } : null } } })
  return { wrapper, marker }
}

describe('项目未知写入的读取缓存失效', () => {
  it.each(['notifications', 'resources', 'webhooks', 'secrets'] as const)('persists %s markers through the actual SDK storage validation', area => {
    const sdk = createPluginSDK({ pluginId: 'training-core', permissions: [] })
    sdk.storage.clear()
    const ctx = harness(area, sdk.storage)
    ctx.marker.mark('f0050000-0000-4000-8000-000000000091')
    const keys = Object.keys(localStorage).filter(key => key.startsWith('plugin:training-core:project-read-uncertain:'))
    expect(keys).toHaveLength(1)
    const storageKey = keys[0]!.slice('plugin:training-core:'.length)
    expect(sdk.storage.get(storageKey)).toBe(true)
    ctx.wrapper.unmount()
    const nextSdk = createPluginSDK({ pluginId: 'training-core', permissions: [] })
    expect(nextSdk.storage.get(storageKey)).toBe(true)
    nextSdk.storage.clear()
  })
  it('keeps only a non-sensitive invalidation marker through the public SDK across remounts', () => {
    const data = new Map<string, unknown>()
    const storage = { get: <T>(key: string) => data.get(key) as T | undefined, set: vi.fn((key: string, value: unknown) => { data.set(key, value) }) }
    const first = harness('notifications', storage)
    first.marker.mark('uncertain-project')
    expect(storage.set.mock.calls[0]![1]).toBe(true)
    first.wrapper.unmount()
    const next = harness('notifications', storage)
    expect(next.marker.has('uncertain-project')).toBe(true)
    expect(next.marker.has('different-project')).toBe(false)
    next.wrapper.unmount()
    const otherArea = harness('secrets', storage)
    expect(otherArea.marker.has('uncertain-project')).toBe(false)
    otherArea.wrapper.unmount()
  })

  it('does not lose the in-memory invalidation when SDK storage is unavailable', () => {
    const storage = { get: <T>(_key: string): T | undefined => { throw new Error('unavailable') }, set: () => { throw new Error('unavailable') } }
    const ctx = harness('resources', storage)
    ctx.marker.mark('storage-failure-project')
    expect(ctx.marker.has('storage-failure-project')).toBe(true)
    ctx.wrapper.unmount()
  })
})
