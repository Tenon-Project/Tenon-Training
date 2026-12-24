import { describe, expect, it } from 'vitest'
import { formatDistinctRunDisplayName, formatRunDisplayName, parseRunComparisonResponse, parseRunDisplayIdentity } from '@plugin/utils/runTracking.ts'

describe('parseRunComparisonResponse', () => {
  it('parses the live comparison contract with run-value maps', () => {
    const result = parseRunComparisonResponse({
      runs: [{ id: 'run-1', name: 'baseline', status: 'finished', framework: 'pytorch', source: 'sdk' }],
      metrics: [],
      params: [{ key: 'lr', values: { 'run-1': '0.001' } }],
      tags: [{ key: 'stage', values: { 'run-1': 'baseline' } }],
      rankings: {},
    })

    expect(result.params[0]?.values).toEqual([{ run_id: 'run-1', value: '0.001' }])
    expect(result.tags[0]?.values).toEqual([{ run_id: 'run-1', value: 'baseline' }])
  })

  it('rejects a stale array-shaped comparison payload', () => {
    expect(() => parseRunComparisonResponse({
      runs: [],
      metrics: [],
      params: [{ key: 'lr', values: [] }],
      tags: [],
      rankings: {},
    })).toThrow('Training comparison response unavailable')
  })
})


describe('formatRunDisplayName', () => {
  it('uses verified task names and retains separate attempt identities', () => {
    const name = 'venv:00000000-0000-4000-8000-000000000001'
    expect(formatRunDisplayName({ id: 'first', name, display_name: '训练任务', attempt_no: 1 }, '未命名')).toBe('训练任务 #1')
    expect(formatRunDisplayName({ id: 'second', name, display_name: '训练任务', attempt_no: 2 }, '未命名')).toBe('训练任务 #2')
    expect(formatRunDisplayName({ id: 'first', name: '用户自定义名称', display_name: '用户自定义名称' }, '未命名')).toBe('用户自定义名称')
    expect(formatRunDisplayName({ id: '123456789', name }, '未命名')).toBe('未命名 · 12345678')
    expect(formatRunDisplayName({ id: '123456789', name, display_name: '', attempt_no: null }, '未命名')).toBe('未命名 · 12345678')
    expect(formatRunDisplayName({ id: 'a', name: 'external:experiment' }, '未命名')).toBe('external:experiment')
    expect(parseRunDisplayIdentity({ attempt_no: -1, display_name: 'test' })).toEqual({ display_name: 'test' })
    const duplicate = { id: 'abcd1234-uuid', name, display_name: '训练任务', attempt_no: 2 }
    expect(formatDistinctRunDisplayName(duplicate, [duplicate, { ...duplicate, id: 'efgh5678-uuid' }], '未命名')).toBe('训练任务 #2 · abcd1234')
  })
})
