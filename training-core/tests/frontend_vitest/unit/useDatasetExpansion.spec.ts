import { mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { useDatasetExpansion } from '../../../frontend/composables/useDatasetExpansion.ts'

function harness() {
  const ids = ref(['first', 'second'])
  let expansion!: ReturnType<typeof useDatasetExpansion>
  const wrapper = mount(defineComponent({ setup() { expansion = useDatasetExpansion(ids); return () => h('div') } }))
  return { ids, expansion, wrapper }
}
let frames: Map<number, FrameRequestCallback>, sequence = 0
beforeEach(() => {
  frames = new Map()
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { const id = ++sequence; frames.set(id, callback); return id })
  vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id))
})
afterEach(() => vi.unstubAllGlobals())
async function paint() {
  await nextTick()
  for (let pass = 0; pass < 2; pass++) {
    const current = [...frames.entries()]
    for (const [id, callback] of current) { frames.delete(id); callback(0) }
  }
}
describe('数据集版本历史双向展开', () => {
  it('收起中翻页或排序会移除关闭行，保留仍展开的行', async () => {
    const ctx = harness()
    ctx.expansion.toggle('first')
    ctx.expansion.toggle('second')
    await paint()
    ctx.expansion.toggle('first')
    ctx.expansion.settle()
    expect(ctx.expansion.renderedIds.value).toEqual(['second'])
    ctx.expansion.afterLeave('first')
    expect(ctx.expansion.renderedIds.value).toEqual(['second'])
    ctx.wrapper.unmount()
  })
  it('收起开始只隐藏内容，过渡结束才卸载行', async () => {
    const ctx = harness()
    ctx.expansion.toggle('first')
    expect(ctx.expansion.activeIds.value).toEqual(['first'])
    expect(ctx.expansion.renderedIds.value).toEqual(['first'])
    expect(ctx.expansion.visibleIds.value).toEqual([])
    await paint()
    expect(ctx.expansion.visibleIds.value).toEqual(['first'])
    ctx.expansion.toggle('first')
    expect(ctx.expansion.activeIds.value).toEqual([])
    expect(ctx.expansion.renderedIds.value).toEqual(['first'])
    ctx.expansion.afterLeave('first')
    expect(ctx.expansion.renderedIds.value).toEqual([])
    ctx.wrapper.unmount()
  })
  it('快速重新展开不能被旧leave回调删掉，可独立展开多行', async () => {
    const ctx = harness()
    ctx.expansion.toggle('first')
    await paint()
    ctx.expansion.toggle('first')
    ctx.expansion.toggle('first')
    ctx.expansion.afterLeave('first')
    ctx.expansion.toggle('second')
    expect(ctx.expansion.renderedIds.value).toEqual(['first', 'second'])
    ctx.wrapper.unmount()
  })
  it('首次建立折叠布局后才展开，首帧前收起或卸载取消待执行展开', async () => {
    const ctx = harness()
    ctx.expansion.toggle('first')
    await nextTick()
    expect(ctx.expansion.visibleIds.value).toEqual([])
    ctx.expansion.toggle('first')
    await paint()
    expect(ctx.expansion.renderedIds.value).toEqual([])
    ctx.expansion.toggle('second')
    await nextTick()
    ctx.wrapper.unmount()
    await paint()
    expect(ctx.expansion.visibleIds.value).toEqual([])
    expect(frames.size).toBe(0)
  })
  it('过滤或项目切换立即移除旧授权行，不接受未知资源', () => {
    const ctx = harness()
    ctx.expansion.toggle('foreign')
    expect(ctx.expansion.renderedIds.value).toEqual([])
    ctx.expansion.toggle('first')
    ctx.ids.value = ['second']
    expect(ctx.expansion.renderedIds.value).toEqual([])
    ctx.expansion.toggle('second')
    ctx.expansion.reset()
    expect(ctx.expansion.activeIds.value).toEqual([])
    expect(ctx.expansion.renderedIds.value).toEqual([])
    ctx.wrapper.unmount()
  })
})
