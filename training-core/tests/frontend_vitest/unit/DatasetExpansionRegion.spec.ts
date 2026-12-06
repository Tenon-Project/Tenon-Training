import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import DatasetExpansionRegion from '../../../frontend/components/DatasetExpansionRegion.vue'

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })
function render() {
  let naturalHeight = 150, resize!: () => void
  const disconnect = vi.fn()
  vi.stubGlobal('ResizeObserver', class { constructor(callback: () => void) { resize = callback } observe() {} disconnect = disconnect })
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(() => new DOMRect(0, 0, 300, naturalHeight))
  const wrapper = mount(DatasetExpansionRegion, { props: { expanded: false }, slots: { default: '<section>Version history</section>' } })
  return { wrapper, disconnect, resize: (height: number) => { naturalHeight = height; resize() } }
}
describe('异步版本内容高度过渡', () => {
  it('初始折叠，展开和异步数据增加时分别设置可过渡的实际高度', async () => {
    const ctx = render()
    expect(ctx.wrapper.attributes('style')).toContain('height: 0px')
    await ctx.wrapper.setProps({ expanded: true })
    expect(ctx.wrapper.attributes('style')).toContain('height: 150px')
    ctx.resize(220)
    await ctx.wrapper.vm.$nextTick()
    expect(ctx.wrapper.attributes('style')).toContain('height: 220px')
    await ctx.wrapper.setProps({ expanded: false })
    expect(ctx.wrapper.attributes('style')).toContain('height: 0px')
    ctx.wrapper.unmount()
    expect(ctx.disconnect).toHaveBeenCalledOnce()
  })
  it('展开或快速重开时的旧结束事件不卸载内容', async () => {
    const ctx = render()
    await ctx.wrapper.setProps({ expanded: true })
    await ctx.wrapper.trigger('transitionend', { propertyName: 'height' })
    expect(ctx.wrapper.emitted('collapsed')).toBeUndefined()
    await ctx.wrapper.setProps({ expanded: false })
    await ctx.wrapper.trigger('transitionend', { propertyName: 'opacity' })
    expect(ctx.wrapper.emitted('collapsed')).toBeUndefined()
    await ctx.wrapper.trigger('transitionend', { propertyName: 'height' })
    expect(ctx.wrapper.emitted('collapsed')).toHaveLength(1)
    ctx.wrapper.unmount()
  })
})
