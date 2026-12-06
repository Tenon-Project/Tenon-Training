import { describe, expect, it } from 'vitest'
import { parseExperimentTab } from '../../frontend/composables/experimentTabs.ts'

describe('实验标签深链权限', () => {
  it.each(['jobs', 'tracking', 'reports'] as const)('只恢复有权限的%s标签', tab => {
    expect(parseExperimentTab(tab, { jobs: true, tracking: true, reports: true })).toBe(tab)
    expect(parseExperimentTab(tab, { jobs: false, tracking: false, reports: false })).toBe('overview')
  })
  it.each([undefined, null, ['jobs'], 'future', 1])('未知或重复查询值%s回到概览', value => {
    expect(parseExperimentTab(value, { jobs: true, tracking: true, reports: true })).toBe('overview')
  })
})
