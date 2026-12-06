import { describe, expect, it, vi } from 'vitest'
import { loadProjectPages } from '../../../frontend/composables/projectListPages.ts'

function page(currentPage: number, total = 201) {
  const length = Math.max(0, Math.min(200, total - (currentPage - 1) * 200))
  return { currentPage, maxPage: Math.ceil(total / 200),
    list: Array.from({ length }, (_, i) => ({ id: String((currentPage - 1) * 200 + i) })) }
}

describe('项目目录分页', () => {
  it('读取后续页，保留全部项目', async () => {
    const read = vi.fn(async (number: number) => page(number))
    const rows = await loadProjectPages(read, () => true)
    expect(rows).toHaveLength(201)
    expect(rows[200].id).toBe('200')
    expect(read.mock.calls).toEqual([[1], [2]])
  })
  it('接受真实空目录', async () => {
    expect(await loadProjectPages(async () => page(1, 0), () => true)).toEqual([])
  })
  it.each(['pages', 'duplicate', 'short', 'currentPage', 'invalid', 'maximum'])('拒绝%s错误而非显示部分数据', async kind => {
    const read = vi.fn(async (number: number) => {
      const result = page(number)
      if (number === 2 && kind === 'pages') result.maxPage = 3
      if (number === 2 && kind === 'duplicate') result.list[0].id = '0'
      if (kind === 'short') result.list.pop()
      if (kind === 'currentPage') result.currentPage = 0
      if (kind === 'invalid') result.maxPage = NaN
      if (kind === 'maximum') result.maxPage = 51
      return result
    })
    await expect(loadProjectPages(read, () => true)).rejects.toThrow()
  })
  it('取消后不继续读取后续页', async () => {
    let current = true
    const read = vi.fn(async (number: number) => { current = false; return page(number) })
    expect(await loadProjectPages(read, () => current)).toEqual([])
    expect(read).toHaveBeenCalledTimes(1)
  })
})
