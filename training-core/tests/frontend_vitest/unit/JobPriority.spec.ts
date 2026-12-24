import { describe, expect, it } from 'vitest'
import { formatJobPriority, jobPriorityOptions } from '@plugin/utils/jobPriority.ts'

const t = (key: string, fallback?: string | Record<string, string | number>) =>
  typeof fallback === 'string' ? fallback : key

describe('job priority presentation', () => {
  it('uses the actual existing scheduling values consistently', () => {
    expect(jobPriorityOptions(t)).toEqual([
      { label: '普通', value: 0 }, { label: '高', value: 5 }, { label: '紧急', value: 10 },
    ])
    expect([0, '0', 5, '5', 10, '10'].map(value => formatJobPriority(value, t))).toEqual([
      '普通', '普通', '高', '高', '紧急', '紧急',
    ])
  })
  it('preserves externally assigned numeric priorities and unavailable values without inventing a class', () => {
    expect([4, -1, '12', '0x0', 'external'].map(value => formatJobPriority(value, t))).toEqual(['4', '-1', '12', '0x0', 'external'])
    expect(formatJobPriority(undefined, t)).toBe('—')
    expect(formatJobPriority(null, t, '空')).toBe('空')
    expect(formatJobPriority(' ', t)).toBe('—')
  })
})
