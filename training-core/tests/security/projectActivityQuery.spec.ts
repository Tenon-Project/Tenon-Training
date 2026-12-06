import { describe, expect, it } from 'vitest'
import { parseProjectActivityQuery, projectActivityQuery } from '../../frontend/composables/projectActivityQuery.ts'

describe('项目活动分页深链', () => {
  it('恢复合法页长、页号及排序，默认参数不污染URL', () => {
    const options = { page: 2, pageSize: 5, sortBy: 'name', descending: true }
    expect(parseProjectActivityQuery(projectActivityQuery(options), 'experiments')).toEqual(options)
    expect(projectActivityQuery({ page: 1, pageSize: 10, sortBy: '', descending: false })).toEqual({})
  })
  it.each([{ page: ['2'] }, { page: '-2' }, { page: '1.5' }, { pageSize: '500' }, { sortBy: 'project_id' }, { sortBy: 'state', sortDesc: ['true'] }])('拒绝重复、非法页或排序%j', query => {
    const parsed = parseProjectActivityQuery(query, 'experiments')
    expect(parsed.page).toBe(1); expect(parsed.pageSize).toBe(10); expect(parsed.sortBy).toBe('')
  })
  it('任务可按状态排序，实验不接受该字段', () => {
    expect(parseProjectActivityQuery({ sortBy: 'state', sortDesc: 'true' }, 'jobs').sortBy).toBe('state')
    expect(parseProjectActivityQuery({ sortBy: 'state', sortDesc: 'true' }, 'experiments').sortBy).toBe('')
  })
})
