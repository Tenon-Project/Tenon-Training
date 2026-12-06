import { describe, expect, it } from 'vitest'
import { parseUserPoolDetail, parseUserPoolList } from '../../../frontend/composables/userPoolParsers.ts'

const item = {
  user_id: 7,
  username: 'admin',
  total_gpu_hours_per_month: '24.00',
  used_this_cycle: '2.00',
  reserved_this_cycle: '1.00',
  remaining_this_cycle: '21.00',
  cpu_cores_limit: null,
  cpu_model: '',
  memory_gb_limit: null,
  storage_gb_limit: null,
  runner_kind_limit: '',
  unlimited: false,
  over_quota: false,
  near_exhausted: false,
  last_reset_at: null,
}

describe('parseUserPoolList', () => {
  it('accepts the real paginated list envelope and preserves an empty list', () => {
    expect(parseUserPoolList({ list: [] })).toEqual([])
    expect(parseUserPoolList({ list: [item] })).toEqual([item])
  })

  it('rejects null or malformed list entries instead of returning a false empty state', () => {
    expect(() => parseUserPoolList(null)).toThrow('invalid user pool list response')
    expect(() => parseUserPoolList({ list: null })).toThrow('invalid user pool list response')
    expect(() => parseUserPoolList({ list: [{ ...item, unlimited: 'false' }] })).toThrow('invalid user pool list response')
  })

  it('parses single user pool detail including optional policy rules', () => {
    const parsed = parseUserPoolDetail({
      ...item,
      gpu_cards_limit: 4,
      gpu_quotas: [{ vendor: 'nvidia', model: 'H100', memory_gb: 80, limit: 2 }],
      runtime_instance_quotas: [{ type: 'code-server', limit: 2 }],
      storage_quotas: [{ type: 'shared', quota_bytes: 1024 }],
    })
    expect(parsed.user_id).toBe(7)
    expect(parsed.gpu_cards_limit).toBe(4)
    expect(parsed.gpu_quotas).toHaveLength(1)
    expect(parsed.runtime_instance_quotas[0].type).toBe('code-server')
    expect(parsed.storage_quotas[0].quota_bytes).toBe(1024)
  })
})
