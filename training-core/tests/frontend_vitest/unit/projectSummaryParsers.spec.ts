import { describe, expect, it } from 'vitest'
import { parseProjectMembers } from '../../../frontend/composables/projectSummaryParsers.ts'

describe('parseProjectMembers', () => {
  it('uses the member username when the identity projection is absent', () => {
    expect(parseProjectMembers({
      list: [{ user_id: 7, username: 'lin', user: null, role: 'developer', joined_at: null }],
    })).toEqual([{
      user_id: 7,
      username: 'lin',
      user: { id: 7, username: 'lin' },
      role: 'developer',
      joined_at: null,
    }])
  })
})
