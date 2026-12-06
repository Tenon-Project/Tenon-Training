import { describe, expect, it } from 'vitest'
import { resolvePipelineWarnings } from '../../../frontend/composables/pipelineValidationFeedback.ts'

const empty = {
  localWarnings: [], serverWarnings: [], savedValidationError: '后端旧错误',
  isDirty: false, hasErrors: false, savedFailureMessage: 'Translated saved validation failure',
}

describe('pipeline warning feedback', () => {
  it('does not count a topology error again as a warning', () => {
    expect(resolvePipelineWarnings({ ...empty, hasErrors: true })).toEqual([])
  })
  it('does not carry saved errors into an edited draft', () => {
    expect(resolvePipelineWarnings({ ...empty, isDirty: true, localWarnings: ['Missing environment'] })).toEqual(['Missing environment'])
    expect(resolvePipelineWarnings({ ...empty, isDirty: true })).toEqual([])
  })
  it('prefers current server issues over local completeness warnings', () => {
    expect(resolvePipelineWarnings({ ...empty, localWarnings: ['Missing environment'], serverWarnings: ['Missing GPU', 'Missing GPU'] })).toEqual(['Missing GPU'])
  })
  it('uses a localized saved-failure message instead of raw backend text', () => {
    expect(resolvePipelineWarnings(empty)).toEqual(['Translated saved validation failure'])
    expect(resolvePipelineWarnings({ ...empty, savedValidationError: null })).toEqual([])
  })
})
