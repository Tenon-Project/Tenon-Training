import { describe, expect, it } from 'vitest'

import { unwrapTrainingApiPayload } from '../../../frontend/composables/useTrainingApi.ts'

describe('training plugin API payload contract', () => {
  it('unwraps the current success envelope only once', () => {
    expect(unwrapTrainingApiPayload({ status: 1, data: { id: 1 } })).toEqual({ id: 1 })
  })

  it('does not accept legacy double data envelopes', () => {
    const legacy = { data: { status: 1, data: { id: 1 } } }

    expect(unwrapTrainingApiPayload(legacy)).toBe(legacy)
  })
})
