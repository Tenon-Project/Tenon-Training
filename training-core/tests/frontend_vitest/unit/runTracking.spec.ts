import { describe, expect, it } from 'vitest'
import { parseRunComparisonResponse } from '../../../frontend/utils/runTracking.ts'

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
