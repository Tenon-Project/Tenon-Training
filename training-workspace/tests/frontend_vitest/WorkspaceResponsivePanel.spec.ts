import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import WorkspaceResponsivePanel from '../../frontend/components/WorkspaceResponsivePanel.vue'

afterEach(() => vi.unstubAllGlobals())

describe('WorkspaceResponsivePanel', () => {
  it('switches between drawer and sheet without changing the open state', async () => {
    let changed: (() => void) | undefined
    const removeEventListener = vi.fn()
    const media = {
      matches: false,
      addEventListener: vi.fn((_event: string, listener: () => void) => { changed = listener }),
      removeEventListener,
    }
    vi.stubGlobal('matchMedia', vi.fn(() => media))
    const wrapper = mount(WorkspaceResponsivePanel, {
      props: { modelValue: true, width: 720, label: 'Details' },
      slots: { default: '<template #default="{ mobile }"><span>{{ mobile }}</span></template>' },
      global: { stubs: {
        VNavigationDrawer: { props: ['modelValue'], template: '<aside v-if="modelValue"><slot /></aside>' },
        VBottomSheet: { props: ['modelValue', 'closeOnBack'], emits: ['update:modelValue'], template: '<div v-if="modelValue" data-sheet><button @click="$emit(\'update:modelValue\', false)"/><slot /></div>' },
      } },
    })
    expect(wrapper.find('aside').exists()).toBe(true)
    expect(wrapper.text()).toBe('false')
    media.matches = true
    changed?.()
    await nextTick()
    expect(wrapper.find('aside').exists()).toBe(false)
    expect(wrapper.find('[data-sheet]').exists()).toBe(true)
    expect(wrapper.text()).toBe('true')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    await wrapper.find('button').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[false]])
    wrapper.unmount()
    expect(removeEventListener).toHaveBeenCalledWith('change', changed)
  })
})
