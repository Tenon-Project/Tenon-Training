import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import GpuInventoryNodeDetail from '../../frontend/components/GpuInventoryNodeDetail.vue'
import type { GpuInventoryNode } from '../../frontend/composables/gpuPoolParsers'

const node: GpuInventoryNode = {
  node_id: '00000000-0000-4000-8000-000000000024', name: 'GPU inventory verification node',
  status: 'online', total_gpus: 5, idle_gpus: 0, schedulable: false,
  scheduling_reason: 'no_idle_gpu', last_heartbeat: null, resource_pools: [],
  devices: [
    { vendor: 'NVIDIA', model: 'Tesla P4', memory_gb: 7.5, total_count: 1, idle_count: 0 },
    { vendor: 'NVIDIA', model: 'Tesla V100-SXM2-16GB', memory_gb: 16, total_count: 4, idle_count: 0 },
  ],
}

afterEach(() => vi.unstubAllGlobals())

describe('GPU inventory node detail', () => {
  it('preserves inventory facts across sheet and drawer and emits only a close event', async () => {
    let change: (() => void) | undefined
    const removeEventListener = vi.fn()
    const media = { matches: true, addEventListener: vi.fn((_type: string, callback: () => void) => { change = callback }), removeEventListener }
    vi.stubGlobal('matchMedia', vi.fn(() => media))
    const post = vi.fn()
    const wrapper = mount(GpuInventoryNodeDetail, {
      props: { modelValue: true, node },
      global: {
        provide: { httpClient: { post } },
        stubs: {
          VBottomSheet: { props: ['modelValue'], template: '<div v-if="modelValue" data-sheet><slot /></div>' },
          VNavigationDrawer: { props: ['modelValue'], template: '<aside v-if="modelValue"><slot /></aside>' },
          VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
          VChip: { template: '<span><slot /></span>' },
          VAlert: { template: '<div><slot /></div>' },
        },
      },
    })
    expect(wrapper.find('[data-sheet]').exists()).toBe(true)
    expect(wrapper.text()).toContain('7.5 GB')
    expect(wrapper.text()).toContain('0 / 5')
    expect(wrapper.text()).toContain('暂无空闲 GPU')
    expect(wrapper.text()).not.toContain('8 GB')
    media.matches = false
    change?.()
    await nextTick()
    expect(wrapper.find('aside').exists()).toBe(true)
    expect(wrapper.find('[data-sheet]').exists()).toBe(false)
    await wrapper.get('button[aria-label="关闭"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[false]])
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
    expect(removeEventListener).toHaveBeenCalledWith('change', change)
  })
})
